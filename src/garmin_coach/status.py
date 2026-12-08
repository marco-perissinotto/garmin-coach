"""The sync status object shared by `status --json` and the MCP `get_sync_status` tool (PLAN §6.7). Never refreshes."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any

from . import body, profile
from .clock import Clock, local_today, parse_iso, system_clock
from .fit import store as fit_store
from .garmin.endpoints import REFRESH_TIERS, Tier
from .secrets import key_file_status, key_warning
from .settings import Paths, Settings, get_paths
from .store import repo
from .sync.jobs import active_jobs, list_jobs

_JOB_FIELDS = ("id", "kind", "status", "trigger", "tiers", "calls_done", "calls_planned", "calls_failed",
               "current_step", "queued_at", "started_at", "finished_at", "error")


def _eta_seconds(job: dict[str, Any], settings: Settings, clock: Clock) -> int | None:
    gap_ms = settings.fit.call_gap_ms if job.get("kind") == "fit" else settings.sync.min_call_gap_ms
    planned, done = job.get("calls_planned") or 0, job.get("calls_done") or 0
    remaining = max(planned - done - (job.get("calls_failed") or 0), 0)
    started = parse_iso(job.get("started_at"))
    if started and done > 0:
        per_call = (clock() - started).total_seconds() / done
    else:
        per_call = gap_ms / 1000 + 0.5
    return int(remaining * per_call)


def _fit_block(conn: sqlite3.Connection, settings: Settings, paths: Paths, clock: Clock,
               states: dict[str, dict[str, Any]], running: list[dict[str, Any]]) -> dict[str, Any]:
    """FIT coverage, the F cooldown and the running / last fit job (docs/FIT.md)."""
    now = clock()
    out = fit_store.coverage(conn, settings, paths, local_today(now))
    cd = states.get(Tier.F.value, {}).get("cooldown_until")
    out["cooldown_until"] = cd.isoformat() if cd and cd > now else None
    j = next((x for x in running if x["kind"] == "fit" and x["status"] == "running"),
             next((x for x in running if x["kind"] == "fit"), None))
    if j is not None:
        out["job"] = {k: j[k] for k in ("id", "status", "calls_done", "calls_planned", "current_step")}
        out["job"]["eta_seconds"] = _eta_seconds(j, settings, clock)
    last = conn.execute("SELECT * FROM job WHERE kind='fit' AND status NOT IN ('queued','running') "
                        "ORDER BY id DESC LIMIT 1").fetchone()
    if last is not None:
        out["last_job"] = {k: last[k] for k in ("id", "status", "calls_done", "error", "finished_at")}
    return out


def build_status(conn: sqlite3.Connection, settings: Settings, clock: Clock = system_clock,
                 paths: Paths | None = None) -> dict[str, Any]:
    now = clock()
    states = repo.tier_states(conn)
    tiers: dict[str, Any] = {}
    cooldowns, errors = [], []
    for t in (*REFRESH_TIERS, Tier.H):
        st = states.get(t.value, {})
        last = st.get("last_completed_at")
        ttl = None if t == Tier.H else settings.ttl_minutes(t.value)  # H = history: done once, no TTL
        cd = st.get("cooldown_until")
        tiers[t.value] = {
            "age_minutes": None if last is None else int((now - last).total_seconds() // 60),
            "ttl_minutes": ttl,
            "stale": last is None or (ttl is not None and now - last > timedelta(minutes=ttl)),
            "last_completed_at": last.isoformat() if last else None,
            "cooldown_until": cd.isoformat() if cd and cd > now else None,
            "last_error": st.get("last_error"),
        }
        if cd and cd > now:
            cooldowns.append(cd)
        if st.get("last_error"):
            errors.append((st.get("last_attempt_at") or now, st["last_error"]))
    h = states.get("H", {})
    running = active_jobs(conn)
    job = None
    if running:
        j = next((x for x in running if x["status"] == "running"), running[0])
        job = {k: j[k] for k in _JOB_FIELDS}
        job["eta_seconds"] = _eta_seconds(j, settings, clock)
    last_jobs = [
        {k: j[k] for k in ("id", "kind", "status", "trigger", "tiers", "calls_done", "calls_planned", "calls_failed",
                           "finished_at", "error")}
        for j in list_jobs(conn, 5) if j["status"] not in ("queued", "running")
    ]
    key = key_file_status()
    paths = paths or get_paths()
    return {
        "history_loaded": h.get("last_completed_at") is not None,
        "history_loaded_at": h["last_completed_at"].isoformat() if h.get("last_completed_at") else None,
        "tiers": tiers,
        "job": job,
        "last_jobs": last_jobs,
        "cooldown_until": max(cooldowns).isoformat() if cooldowns else None,
        "last_error": max(errors, key=lambda e: e[0])[1] if errors else None,
        "key_age_days": key.age_days,
        "key_warning": key_warning(key),
        "profile": profile.status(paths).as_dict(),
        "body_log": body.summary(body.load_body_log(paths, local_today(now)), local_today(now)),
        "fit": _fit_block(conn, settings, paths, clock, states, running),
    }
