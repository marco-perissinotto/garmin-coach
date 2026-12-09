"""garmin-coach command line (PLAN §6.1, §9.1): doctor, backfill, sync, normalize, status, jobs, context, fit,
profile, body, mcp, install."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import typer

from .app import App
from .garmin.endpoints import REFRESH_TIERS, Tier
from .secrets import setup_logging


class _LazyModule:
    """Import the sync engine on first use: offline commands (context show --offline) never need it."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        import importlib

        return getattr(importlib.import_module(self._name), attr)


jobs_mod: Any = _LazyModule("garmin_coach.sync.jobs")
normalize_mod: Any = _LazyModule("garmin_coach.sync.normalize")


def startup_check(*args: Any, **kwargs: Any) -> Any:
    from .sync.startup import startup_check as check

    return check(*args, **kwargs)


def build_status(*args: Any, **kwargs: Any) -> Any:
    from .status import build_status as build

    return build(*args, **kwargs)

app_cli = typer.Typer(no_args_is_help=True, add_completion=False, help="Local Garmin cache + coaching context.")
jobs_cli = typer.Typer(no_args_is_help=True, help="Job history and control.")
app_cli.add_typer(jobs_cli, name="jobs")
context_cli = typer.Typer(no_args_is_help=True, help="Context packs for the coach (Markdown + JSON).")
app_cli.add_typer(context_cli, name="context")
install_cli = typer.Typer(no_args_is_help=True, help="Register the MCP server in Claude Desktop / Claude Code.")
app_cli.add_typer(install_cli, name="install")
fit_cli = typer.Typer(no_args_is_help=True, help="FIT files: historical download, offline re-parse, inspection.")
app_cli.add_typer(fit_cli, name="fit")
profile_cli = typer.Typer(no_args_is_help=True, help="Personal files: where they live, sharing them between machines.")
app_cli.add_typer(profile_cli, name="profile")
body_cli = typer.Typer(no_args_is_help=True, help="Weight and body composition: body-log.csv in the profile folder.")
app_cli.add_typer(body_cli, name="body")


class _LazyConsole:
    """rich is imported on first use only: `context show --offline` must start fast (PLAN Phase 2 acceptance)."""

    def __init__(self, stderr: bool) -> None:
        self._stderr = stderr
        self._console: Any = None

    @property
    def real(self) -> Any:
        if self._console is None:
            from rich.console import Console

            self._console = Console(stderr=self._stderr)
        return self._console

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


console = _LazyConsole(stderr=False)
err = _LazyConsole(stderr=True)
REPO_ROOT = Path(__file__).resolve().parents[2]


def _app(console_level: int = logging.WARNING) -> App:
    a = App.load()
    setup_logging(a.paths, console_level=console_level)
    return a


def _parse_tiers(value: str | None) -> set[Tier]:
    if not value:
        return set(REFRESH_TIERS)
    try:
        return {Tier(x.strip().upper()) for x in value.split(",") if x.strip()}
    except ValueError:
        raise typer.BadParameter("tiers are letters among A,B,C,D,E") from None


def _spawn_detached(args: list[str]) -> int:
    """--background in a CLI: the job must outlive this process, so run it in a detached child."""
    cmd = [sys.executable, "-m", "garmin_coach", *args]
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs).pid  # noqa: S603 - fixed argv, no shell


def _wait_job(a: App, job_id: int, *, quiet: bool = False) -> dict[str, Any]:
    """Foreground wait with a progress bar. Ctrl-C stops waiting; the job dies with this process and is resumed
    by the next start (orphan -> resume)."""
    conn = a.connect()
    job = jobs_mod.get_job(conn, job_id) or {}
    if quiet:
        while job.get("status") not in jobs_mod.TERMINAL:
            time.sleep(0.5)
            job = jobs_mod.get_job(conn, job_id) or {}
        return job
    from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

    with Progress(TextColumn("[bold]#{task.fields[jid]} {task.fields[kind]}"), BarColumn(), MofNCompleteColumn(),
                  TimeElapsedColumn(), TextColumn("{task.description}"), console=err.real, transient=False) as bar:
        task = bar.add_task("queued", total=None, jid=job_id, kind=job.get("kind", ""))
        while True:
            job = jobs_mod.get_job(conn, job_id) or {}
            planned = job.get("calls_planned") or None
            done = (job.get("calls_done") or 0) + (job.get("calls_failed") or 0)
            bar.update(task, total=planned, completed=done, description=(job.get("current_step") or job.get("status") or "")[:70])
            if job.get("status") in jobs_mod.TERMINAL:
                break
            time.sleep(0.5)
    conn.close()
    return job


def _report(job: dict[str, Any]) -> None:
    msg = (f"job #{job.get('id')} {job.get('status')}: {job.get('calls_done')}/{job.get('calls_planned')} calls ok, "
           f"{job.get('calls_failed')} failed ({job.get('notes') or ''})")
    if job.get("error"):
        msg += f" - {job['error']}"
    err.print(msg)


def _follow_chain(a: App, kind: str, tiers: set[Tier], *, quiet: bool) -> dict[str, Any]:
    """Enqueue a job of ``kind`` (or follow the active one) and follow its chain of budget-limited continuations
    until it ends (D-033, D-073). Returns the last job."""
    active = a.jobs.has_active(kind=kind)
    jid = active["id"] if active else a.jobs.enqueue(kind, tiers, "cli")
    if active:
        err.print(f"{kind} job #{jid} already active; following it")
    while True:
        job = _wait_job(a, jid, quiet=quiet)
        _report(job)
        nxt = a.jobs.has_active(kind=kind)
        if job.get("status") != "partial" or not nxt:
            return job
        jid = nxt["id"]


def _fit_cooldown(a: App) -> str | None:
    from .store import repo

    cd = repo.tier_states(a.conn).get(Tier.F.value, {}).get("cooldown_until")
    return cd.isoformat() if cd and cd > a.clock() else None


def _run_startup_then(a: App, *, refresh_stale: bool) -> None:
    jid = startup_check(a.jobs, a.settings, trigger="cli", refresh_stale=refresh_stale)
    if jid:
        err.print(f"startup check: enqueued job #{jid} ({jobs_mod.get_job(a.conn, jid)['kind']})")  # type: ignore[index]
        _report(_wait_job(a, jid))


# -- commands ----------------------------------------------------------------------------------------------------
@app_cli.command()
def doctor(offline: Annotated[bool, typer.Option("--offline", help="Skip the token exchange/API probe.")] = False) -> None:
    """Check key file, token exchange, database and config/knowledge files. Never prints secrets."""
    from .doctor import run_doctor

    a = _app()
    checks, nxt = run_doctor(a.paths, a.settings, repo_root=REPO_ROOT, online=not offline, clock=a.clock)
    for c in checks:
        mark = "[green]OK  [/]" if c.ok else ("[red]FAIL[/]" if c.critical else "[yellow]WARN[/]")
        console.print(f"{mark} {c.name}: {c.detail}", highlight=False)
    failed = any(not c.ok and c.critical for c in checks)
    console.print(f"\nNext: [bold]{nxt}[/]", highlight=False)
    raise typer.Exit(1 if failed else 0)


@app_cli.command()
def backfill(
    days: Annotated[int | None, typer.Option(help="History window in days (default settings.sync.backfill_days).")] = None,
    fit: Annotated[bool, typer.Option("--fit", help="When the history is loaded, also run `fit backfill`.")] = False,
    background: Annotated[bool, typer.Option("--background", help="Run detached; watch with `status --watch`.")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", hidden=True)] = False,
) -> None:
    """Load history (idempotent, resumable). Exit code 0 done, 2 partial, 1 failed."""
    if background:
        pid = _spawn_detached(["backfill", "--quiet"] + (["--days", str(days)] if days else []) +
                              (["--fit"] if fit else []))
        err.print(f"backfill started in background (pid {pid}); watch with: garmin-coach status --watch")
        return
    a = _app()
    if days:
        a.settings.sync.backfill_days = days
    jobs_mod.cleanup_orphans(a.conn, a.settings)
    job = _follow_chain(a, "backfill", {Tier.H}, quiet=quiet)
    if fit and job.get("status") == "done":
        if not a.settings.fit.download:
            err.print("fit.download is false in settings.yaml: FIT backfill skipped")
        elif cd := _fit_cooldown(a):
            err.print(f"FIT downloads are in cooldown until {cd} (rate limit protection): FIT backfill skipped")
        else:
            job = _follow_chain(a, "fit", {Tier.F}, quiet=quiet)
    raise typer.Exit(jobs_mod.EXIT_CODES.get(job.get("status", "failed"), 1))


@app_cli.command()
def sync(
    tier: Annotated[str | None, typer.Option("--tier", help="Comma-separated tiers, e.g. A,B (default all A-E).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Ignore TTLs and refetch the tiers now.")] = False,
    background: Annotated[bool, typer.Option("--background", help="Run detached; watch with `status --watch`.")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", hidden=True)] = False,
) -> None:
    """Refresh now. Without --force the TTLs apply, so it is a no-op when everything is fresh."""
    tiers = _parse_tiers(tier)
    if background:
        args = ["sync", "--quiet"] + (["--tier", tier] if tier else []) + (["--force"] if force else [])
        pid = _spawn_detached(args)
        err.print(f"sync started in background (pid {pid}); watch with: garmin-coach status --watch")
        return
    a = _app()
    _run_startup_then(a, refresh_stale=False)
    jid = a.jobs.enqueue("refresh", tiers, "cli", force=force)
    job = _wait_job(a, jid, quiet=quiet)
    _report(job)
    raise typer.Exit(jobs_mod.EXIT_CODES.get(job.get("status", "failed"), 1))


@app_cli.command()
def normalize(all_: Annotated[bool, typer.Option("--all", help="Rebuild every normalized table from raw.")] = False) -> None:
    """Rebuild normalized tables from raw_payload. Offline: never contacts Garmin."""
    if not all_:
        raise typer.BadParameter("only `normalize --all` is supported")
    a = _app()
    t0 = time.perf_counter()
    n = normalize_mod.rebuild_all(a.conn)
    counts = {t: a.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in normalize_mod.NORMALIZED_TABLES}
    err.print(f"normalized {n} payloads in {time.perf_counter() - t0:.2f}s: " +
              ", ".join(f"{k}={v}" for k, v in counts.items()))


def _status_table(s: dict[str, Any]) -> Any:
    from rich.table import Table

    t = Table(title="garmin-coach cache", show_lines=False)
    for col in ("tier", "age", "ttl", "state", "note"):
        t.add_column(col)
    for name, v in s["tiers"].items():
        age = "never" if v["age_minutes"] is None else f"{v['age_minutes']} min"
        ttl = "once" if v["ttl_minutes"] is None else f"{v['ttl_minutes']} min"
        if name == "H":
            state = "[green]loaded[/]" if not v["stale"] else "[yellow]not loaded[/]"
        else:
            state = "[red]stale[/]" if v["stale"] else "[green]fresh[/]"
        note = f"cooldown until {v['cooldown_until']}" if v["cooldown_until"] else (v["last_error"] or "")
        t.add_row("H (history)" if name == "H" else name, age, ttl, state, note[:70])
    hist = f"loaded {s['history_loaded_at']}" if s["history_loaded"] else "[yellow]not loaded[/]"
    t.caption = f"history: {hist} | key age: {s['key_age_days']} d"
    if s.get("key_warning"):
        t.caption += f"\n[yellow]{s['key_warning']}[/]"
    prof = s.get("profile") or {}
    if prof.get("shared"):
        t.caption += f"\nprofile: {prof['path']} (shared)"
        if not prof["reachable"]:
            t.caption += " [red]NOT REACHABLE[/]"
        elif prof["conflicts"]:
            t.caption += f" [yellow]possible conflict copies: {', '.join(prof['conflicts'])}[/]"
    bl = s.get("body_log") or {}
    if bl.get("rows"):
        last = bl["last"]
        when = f"{last['date']} {last['time']}" if last.get("time") else last["date"]
        t.caption += (f"\nbody log: {bl['rows']} weigh-ins, last {when} {last['weight_kg']} kg "
                      f"({bl['days_since_last']} d ago)")
    if bl.get("problems"):
        t.caption += f"\n[yellow]body log: {len(bl['problems'])} problems (garmin-coach body show)[/]"
    fit = s.get("fit") or {}
    if fit:
        t.caption += (f"\nFIT: {fit['ok']} ok · {fit['pending']} pending · {fit['no_file']} no file · "
                      f"{fit['parse_error']} parse error · {fit['files_mb']} MB"
                      + ("" if fit["enabled"] else " (download disabled)")
                      + (f" · cooldown until {fit['cooldown_until']}" if fit.get("cooldown_until") else ""))
        fj, lj = fit.get("job"), fit.get("last_job")
        if fj:
            t.caption += (f"\nFIT job #{fj['id']} {fj['status']}: {fj['calls_done']}/{fj['calls_planned']} | "
                          f"{fj['current_step'] or ''} | ETA {fj['eta_seconds']} s")
        elif lj:
            t.caption += f"\nlast FIT job #{lj['id']} {lj['status']} at {lj['finished_at']}"
    j = s.get("job")
    if j:
        t.caption += (f"\njob #{j['id']} {j['kind']} {j['status']}: {j['calls_done']}/{j['calls_planned']} "
                      f"({j['calls_failed']} failed) | {j['current_step'] or ''} | ETA {j['eta_seconds']} s")
    elif s["last_jobs"]:
        lj = s["last_jobs"][0]
        t.caption += f"\nlast job #{lj['id']} {lj['kind']} {lj['status']} at {lj['finished_at']}"
    return t


@app_cli.command()
def status(
    watch: Annotated[bool, typer.Option("--watch", help="Refresh every 2 s until the running job ends.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable, same object as get_sync_status.")] = False,
) -> None:
    """Cache age per tier, history loaded?, running job with progress, cooldowns, key age. Never refreshes."""
    a = _app()
    s = build_status(a.conn, a.settings, paths=a.paths)
    if as_json:
        print(json.dumps(s, indent=2, default=str))
        return
    if not watch:
        console.print(_status_table(s))
        return
    try:
        from rich.live import Live

        with Live(_status_table(s), console=console.real, refresh_per_second=1) as live:
            seen_job = s.get("job") is not None
            while True:
                time.sleep(2)
                s = build_status(a.conn, a.settings, paths=a.paths)
                live.update(_status_table(s))
                seen_job = seen_job or s.get("job") is not None
                if seen_job and s.get("job") is None:
                    break
    except KeyboardInterrupt:
        pass


@jobs_cli.command("list")
def jobs_list(limit: int = 20) -> None:
    from rich.table import Table

    a = _app()
    t = Table()
    for col in ("id", "kind", "trigger", "tiers", "status", "calls", "failed", "queued", "finished", "error"):
        t.add_column(col)
    for j in jobs_mod.list_jobs(a.conn, limit):
        t.add_row(str(j["id"]), j["kind"], j["trigger"], j["tiers"], j["status"],
                  f"{j['calls_done']}/{j['calls_planned']}", str(j["calls_failed"]), j["queued_at"] or "",
                  j["finished_at"] or "", (j["error"] or "")[:40])
    console.print(t)


@jobs_cli.command("show")
def jobs_show(job_id: int) -> None:
    a = _app()
    j = jobs_mod.get_job(a.conn, job_id)
    if j is None:
        raise typer.Exit(1)
    print(json.dumps(j, indent=2))


@jobs_cli.command("cancel")
def jobs_cancel(job_id: int) -> None:
    a = _app()
    err.print(jobs_mod.request_cancel(a.conn, job_id) or "no such job")


@jobs_cli.command("prune")
def jobs_prune(keep: int = 50) -> None:
    a = _app()
    err.print(f"deleted {jobs_mod.prune_jobs(a.conn, keep)} job rows")


# -- FIT (docs/FIT.md) -----------------------------------------------------------------------------------
@fit_cli.command("backfill")
def fit_backfill(
    days: Annotated[int | None, typer.Option(help="Only activities of the last N days (default fit.backfill_days; "
                                                  "0 = the whole history in the cache).")] = None,
    background: Annotated[bool, typer.Option("--background", help="Run detached; watch with `status --watch`.")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", hidden=True)] = False,
) -> None:
    """Download and parse the FIT files of past activities (resumable).

    Every activity without a download attempt, newest first, in chained jobs of fit.backfill_budget_calls calls that
    pause when a question needs Garmin. Exit code 0 done, 2 partial, 1 failed."""
    if background:
        pid = _spawn_detached(["fit", "backfill", "--quiet"] + ([] if days is None else ["--days", str(days)]))
        err.print(f"FIT backfill started in background (pid {pid}); watch with: garmin-coach status --watch")
        return
    a = _app()
    if days is not None:
        a.settings.fit.backfill_days = days
    if not a.settings.fit.download:
        err.print("fit.download is false in settings.yaml: nothing to do")
        raise typer.Exit(1)
    _run_startup_then(a, refresh_stale=False)
    if cd := _fit_cooldown(a):
        err.print(f"FIT downloads are in cooldown until {cd} (rate limit protection): try again later")
        raise typer.Exit(1)
    job = _follow_chain(a, "fit", {Tier.F}, quiet=quiet)
    raise typer.Exit(jobs_mod.EXIT_CODES.get(job.get("status", "failed"), 1))


@fit_cli.command("reparse")
def fit_reparse(
    activity_ids: Annotated[list[int] | None, typer.Argument(help="Only these activities.")] = None,
    all_: Annotated[bool, typer.Option("--all", help="Every kept ZIP, whatever its parser version.")] = False,
) -> None:
    """Offline: rebuild FIT summaries from the kept ZIPs.

    Default: those written by an older parser or that failed to parse. To download a file again, delete its rows by
    hand:
    DELETE FROM activity_fit WHERE activity_id=N; DELETE FROM sync_state WHERE endpoint='activity.download' AND
    key='N'; then run `garmin-coach fit backfill`."""
    from collections import Counter

    from .fit import store as fit_store

    a = _app()
    missing: list[int] = []
    if activity_ids:
        todo = list(activity_ids)
    else:
        todo, missing = fit_store.reparse_candidates(a.conn, everything=all_)
    t0 = time.perf_counter()
    counts: Counter[str] = Counter()
    for aid in todo:
        status = fit_store.reparse(a.conn, a.paths, a.settings, aid, a.clock())
        if status == "no_file":
            missing.append(aid)
        else:
            counts[status] += 1
    err.print(f"re-parsed {sum(counts.values())} files in {time.perf_counter() - t0:.1f}s: "
              + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing to do"))
    if missing:
        shown = ", ".join(str(x) for x in missing[:20]) + (" ..." if len(missing) > 20 else "")
        err.print(f"no file kept for {len(missing)} activities ({shown}): delete the `activity_fit` and "
                  "`sync_state` rows to re-download (see --help)")


@fit_cli.command("show")
def fit_show(
    activity_id: int,
    as_json: Annotated[bool, typer.Option("--json", help="The whole FitSummary as JSON.")] = False,
) -> None:
    """Offline: print the FIT summary of one activity (debug aid)."""
    from .fit import store as fit_store

    a = _app()
    s = fit_store.summary(a.conn, activity_id)
    if s is None:
        row = a.conn.execute("SELECT status, error FROM activity_fit WHERE activity_id=?", (activity_id,)).fetchone()
        err.print(f"activity {activity_id}: " + (f"FIT {row['status']}" + (f" ({row['error']})" if row["error"] else "")
                                                 if row else "no FIT downloaded"))
        raise typer.Exit(1)
    _utf8_stdout()
    if as_json:
        print(json.dumps(s, indent=2, ensure_ascii=False))
        return
    from rich.table import Table

    sess = Table(title=f"FIT {activity_id}: session", show_header=False)
    for k, v in s.get("session", {}).items():
        sess.add_row(k, str(v))
    console.print(sess)
    zones = s.get("zones") or {}
    for kind in ("hr", "power"):
        z = zones.get(kind)
        if z:
            console.print(f"zones {kind} ({zones.get('source')}): time_s={z.get('time_s')} "
                          f"bounds={z.get('boundaries_bpm') or z.get('boundaries_w') or z.get('floors_bpm')}",
                          highlight=False)
    laps = Table(title="laps")
    cols = ("i", "timer_s", "distance_m", "avg_hr", "avg_power", "avg_speed_mps", "intensity")
    for c in cols:
        laps.add_column(c)
    for lap in s.get("laps", []):
        laps.add_row(*(str(lap.get(c, "")) for c in cols))
    console.print(laps)
    for key in ("intervals", "dynamics", "records", "device"):
        if key in s:
            console.print(f"{key}: {json.dumps(s[key], ensure_ascii=False)}", highlight=False)


# -- context packs (PLAN §8) --------------------------------------------------------------------------------------
# In the CLI every tier a pack needs (render.PACK_TIERS) is refreshed synchronously.
def _fresh(a: App, tiers: set[Tier], max_age: int | None) -> Any:
    """Startup check + synchronous freshness gate. Returns the Freshness object (or None when nothing to check)."""
    if not tiers:
        return None
    _run_startup_then(a, refresh_stale=False)
    from datetime import timedelta

    ma = None if max_age is None else {t: timedelta(minutes=max_age) for t in tiers}
    return a.gate(background=False).ensure_fresh(tiers, ma, trigger="cli")


def _utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252


@context_cli.command("show")
def context_show(
    what: Annotated[str, typer.Argument(help="daily | weekly | 7d | 28d | events | athlete | recent | instructions")] = "daily",
    offline: Annotated[bool, typer.Option("--offline", help="Never contact Garmin: render from the cache.")] = False,
    max_age: Annotated[int | None, typer.Option("--max-age", help="Override the TTL in minutes (0 = force).")] = None,
) -> None:
    """Print a pack, ready to paste into a chat. Refreshes the tiers it needs first unless --offline."""
    from .context import render

    if what not in render.ALIASES:
        raise typer.BadParameter(f"choose one of: {', '.join(render.ALIASES)}")
    a = _app()
    fr = None if offline else _fresh(a, set(render.PACK_TIERS[what]), max_age)
    _, texts = render.build_and_render(a.conn, a.paths, a.settings, clock=a.clock, freshness=fr,
                                       names=render.ALIASES[what], write=False)
    _utf8_stdout()
    print("\n".join(texts.values()), end="")


@context_cli.command("build")
def context_build(
    offline: Annotated[bool, typer.Option("--offline", help="Never contact Garmin: build from the cache.")] = False,
) -> None:
    """Recompute metrics and write every pack + context.json to <app data>/context/."""
    from .context import render

    a = _app()
    fr = None if offline else _fresh(a, set(REFRESH_TIERS), None)
    _, texts = render.build_and_render(a.conn, a.paths, a.settings, clock=a.clock, freshness=fr)
    for name, tokens in render.token_report(texts).items():
        err.print(f"{name}.md  ~{tokens} token")
    err.print(f"written to {a.paths.context_dir}")


@context_cli.command("export")
def context_export(
    zip_: Annotated[bool, typer.Option("--zip", help="Bundle the packs into a zip.")] = True,
    offline: Annotated[bool, typer.Option("--offline", help="Never contact Garmin: export from the cache.")] = False,
) -> None:
    """Refresh everything (unless --offline), rebuild the packs and bundle them."""
    from .context import render

    a = _app()
    fr = None if offline else _fresh(a, set(REFRESH_TIERS), None)
    render.build_and_render(a.conn, a.paths, a.settings, clock=a.clock, freshness=fr)
    target = render.export_zip(a.paths, a.clock) if zip_ else a.paths.context_dir
    err.print(f"exported: {target}")


@app_cli.command()
def dashboard(
    open_: Annotated[bool, typer.Option("--open", help="Open the page in the default browser.")] = False,
    refresh: Annotated[bool, typer.Option("--refresh", help="Refresh today's data from Garmin first.")] = False,
) -> None:
    """Build the local dashboard (<app data>/dashboard/index.html) from the cache; it updates itself after every sync."""
    from .context import render
    from .dashboard import build as dashboard_m

    a = _app()
    fr = _fresh(a, set(render.PACK_TIERS["daily"]), None) if refresh else None
    path = dashboard_m.build(a.conn, a.paths, a.settings, clock=a.clock, freshness=fr)
    err.print(f"dashboard: {path}")
    if open_ and not dashboard_m.open_in_browser(path):
        err.print("could not open a browser: open the file above by hand")


@app_cli.command()
def mcp(
    http: Annotated[bool, typer.Option("--http", help="Streamable HTTP on 127.0.0.1 with a random bearer token.")] = False,
    port: Annotated[int, typer.Option(help="Port for --http (always bound to 127.0.0.1).")] = 8765,
) -> None:
    """Start the MCP server on stdio (runs the startup check first; logs go to stderr/file, never stdout)."""
    from .mcp.server import serve

    serve(_app(), http=http, port=port)


# -- personal files (PLAN §5.1, D-085..D-089) ---------------------------------------------------------------------
@profile_cli.command("show")
def profile_show() -> None:
    """Where the personal files are read from, which ones are there, and possible conflict copies."""
    from datetime import datetime

    from . import profile as profile_m
    from .settings import PROFILE_FILES

    a = _app()
    st = profile_m.status(a.paths)
    kind = "shared between machines" if st.shared else "this machine only"
    console.print(f"profile folder: {st.path} ({kind})", highlight=False)
    if not st.reachable:
        console.print("[red]not reachable[/]: start the sync client and keep the folder available offline")
        raise typer.Exit(1)
    for name in PROFILE_FILES:
        p = st.path / name
        when = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if p.is_file() else "missing"
        console.print(f"  {name:<22} {when}", highlight=False)
    if st.conflicts:
        console.print(f"[yellow]possible conflict copies:[/] {', '.join(st.conflicts)}", highlight=False)
        console.print("Two machines wrote the same file: keep one version and delete the other.")
    if st.shared:
        console.print(f"local copy, not read while linked: {a.paths.local_config_dir}", highlight=False)


@profile_cli.command("link")
def profile_link(
    folder: Annotated[Path, typer.Argument(help="A folder kept in sync between your machines, e.g. in Google Drive.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask before copying into an empty folder.")] = False,
) -> None:
    """Read and write the personal files in FOLDER instead of the app data dir. Database, FIT files and the API
    key stay on this machine. An empty folder receives this machine's files; a folder that already holds a profile
    is used as it is."""
    from . import profile as profile_m

    a = _app()
    try:
        plan = profile_m.plan_link(a.paths, folder)
        if plan.will_copy and not yes:
            console.print(f"{plan.target} holds no profile yet.", highlight=False)
            console.print("If another machine already shares its profile there, answer no and wait for the sync "
                          "client to download it.")
            if not typer.confirm(f"Copy the {len(plan.in_local)} personal files of this machine there?"):
                raise typer.Exit(1)
        plan = profile_m.link(a.paths, folder)
    except (profile_m.ProfileError, OSError) as exc:
        err.print(f"[red]{exc}[/]", highlight=False)
        raise typer.Exit(1) from None
    console.print(f"profile folder: {plan.target}", highlight=False)
    if plan.will_copy:
        console.print(f"copied: {', '.join(plan.in_local)}", highlight=False)
        console.print(f"The originals stay in {a.paths.local_config_dir} as a backup and are no longer read.",
                      highlight=False)
    elif plan.in_target:
        console.print(f"using the profile already there: {', '.join(plan.in_target)}", highlight=False)
        if plan.shadowed:
            console.print(f"[yellow]Not copied, and no longer read:[/] {', '.join(plan.shadowed)} in "
                          f"{a.paths.local_config_dir} differ from the shared ones.", highlight=False)
    else:
        console.print("The folder is empty and so is the local profile: fill it from config/*.example.*")
    console.print("Next: restart Claude (the MCP server reads the folder at start), then: garmin-coach doctor")


@profile_cli.command("unlink")
def profile_unlink() -> None:
    """Go back to the personal files in the app data dir, copying the shared ones there first."""
    from . import profile as profile_m
    from .clock import local_today

    a = _app()
    try:
        res = profile_m.unlink(a.paths, local_today(a.clock()))
    except (profile_m.ProfileError, OSError) as exc:
        err.print(f"[red]{exc}[/]", highlight=False)
        raise typer.Exit(1) from None
    console.print(f"unlinked from {res.was}; profile folder: {a.paths.local_config_dir}", highlight=False)
    if res.copied:
        console.print(f"copied back: {', '.join(res.copied)}", highlight=False)
    else:
        console.print("[yellow]The shared folder was not reachable: the local files are those of the day you "
                      "linked.[/]")
    if res.backups:
        console.print(f"previous local versions kept as: {', '.join(res.backups)}", highlight=False)


# -- body log (docs/BODY.md): local file only, never contacts Garmin or Withings ------------------------------
_BODY_SHOW = (("time", "time", 8), ("weight_kg", "kg", 6), ("fat_pct", "fat%", 5), ("fat_mass_kg", "fat kg", 6),
              ("muscle_mass_kg", "muscle", 6), ("bone_mass_kg", "bone", 5), ("water_pct", "water%", 6),
              ("bmi", "bmi", 5), ("visceral_fat", "visc", 5), ("bmr_kcal", "bmr", 5), ("heart_rate_bpm", "hr", 4),
              ("source", "source", 15))


def _say(text: str, *, style: str | None = None, stderr: bool = False) -> None:
    """Print plain text: no markup, no highlighting (values typed by the athlete may hold brackets)."""
    (err if stderr else console).print(text, style=style, highlight=False, markup=False, soft_wrap=True)


def _when(row: Any) -> str:
    return f"{row.date.isoformat()} {row.time}" if row.time else row.date.isoformat()


@body_cli.command("show")
def body_show(
    days: Annotated[int, typer.Option("--days", help="Weigh-ins of the last N days; 0 = all.")] = 30,
    json_: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Print the weigh-ins of the body log. Offline: reads the local or shared profile folder only."""
    from datetime import timedelta

    from . import body as body_m
    from .clock import local_today

    a = _app()
    if a.paths.shared_profile is not None and not a.paths.config_dir.is_dir():
        _say(f"the shared profile folder {a.paths.config_dir} is not reachable", style="red", stderr=True)
        raise typer.Exit(1)
    today = local_today(a.clock())
    log = body_m.load_body_log(a.paths, today)
    rows = log.rows if days <= 0 else log.between(today - timedelta(days=days - 1), today)
    path = a.paths.config_dir / body_m.BODY_LOG_FILE
    if json_:
        _utf8_stdout()
        print(json.dumps({"file": str(path), "total": len(log.rows), "rows": [r.as_dict() for r in rows],
                          "problems": log.problems}, ensure_ascii=False, indent=2))
        return
    _say(f"{path}: {len(log.rows)} weigh-ins" + ("" if days <= 0 else f", {len(rows)} in the last {days} days"))
    if rows:
        cols = [c for c in _BODY_SHOW if any(body_m.cell(r, c[0]) for r in rows)]
        notes = any(r.note for r in rows)  # the note goes last, unpadded: it can be 120 characters long
        _say("date        " + " ".join(f"{h:>{w}}" for _, h, w in cols) + ("  note" if notes else ""))
        for r in rows:
            _say(f"{r.date.isoformat()}  " + " ".join(f"{body_m.cell(r, c):>{w}}" for c, _, w in cols)
                 + (f"  {r.note or ''}" if notes else ""))
    for p in log.problems:
        _say(p, style="yellow", stderr=True)


@body_cli.command("add")
def body_add(
    date_: Annotated[str, typer.Argument(metavar="DATE", help="Day of the weigh-in, YYYY-MM-DD.")],
    weight: Annotated[str, typer.Argument(metavar="WEIGHT_KG", help="Weight in kg, e.g. 72.4.")],
    time_: Annotated[str | None, typer.Option("--time", help="Local time HH:MM or HH:MM:SS.")] = None,
    fat_pct: Annotated[str | None, typer.Option("--fat-pct", help="Body fat, % of the weight.")] = None,
    fat_mass: Annotated[str | None, typer.Option("--fat-mass", help="Fat mass, kg.")] = None,
    muscle: Annotated[str | None, typer.Option("--muscle", help="Muscle mass, kg.")] = None,
    bone: Annotated[str | None, typer.Option("--bone", help="Bone mass, kg.")] = None,
    water: Annotated[str | None, typer.Option("--water-pct", help="Body water, % of the weight.")] = None,
    water_kg: Annotated[str | None, typer.Option("--water-kg", help="Body water, kg (instead of --water-pct).")] = None,
    bmi: Annotated[str | None, typer.Option("--bmi", help="Body mass index.")] = None,
    visceral: Annotated[str | None, typer.Option("--visceral", help="Visceral fat index of the scale.")] = None,
    bmr: Annotated[str | None, typer.Option("--bmr", help="Basal metabolic rate, kcal/day.")] = None,
    hr: Annotated[str | None, typer.Option("--hr", help="Standing heart rate, bpm.")] = None,
    note: Annotated[str | None, typer.Option("--note", help="Free text, at most 120 characters.")] = None,
    source: Annotated[str, typer.Option("--source", help="withings | withings-export | manual | garmin")] = "manual",
) -> None:
    """Record one weigh-in in the body log. Adding the same weigh-in again changes nothing; a value given again
    replaces the stored one and is reported as old -> new."""
    from . import body as body_m
    from .clock import local_today
    from .settings import ProfileUnavailable

    a = _app()
    values = {"date": date_, "time": time_, "weight_kg": weight, "fat_pct": fat_pct, "fat_mass_kg": fat_mass,
              "muscle_mass_kg": muscle, "bone_mass_kg": bone, "water_pct": water, "water_kg": water_kg,
              "bmi": bmi, "visceral_fat": visceral,
              "bmr_kcal": bmr, "heart_rate_bpm": hr, "source": source, "note": note}
    now = a.clock()
    try:
        row = body_m.make_row(values, local_today(now))
        res = body_m.add_rows(a.paths, [row], now, keep_backups=a.settings.body.backups).results[0]
    except (body_m.BodyLogError, ProfileUnavailable) as exc:
        _say(str(exc), style="red", stderr=True)
        raise typer.Exit(1) from None
    stored = res.row
    line = f"{res.status}: {_when(stored)} {body_m.cell(stored, 'weight_kg')} kg"
    if res.changes:
        line += " (" + ", ".join(f"{k} {'' if o is None else o} -> {n}" for k, (o, n) in res.changes.items()) + ")"
    _say(line)


def _changes_line(res: Any) -> str:
    return f"  {_when(res.row)}: " + ", ".join(f"{k} {'' if o is None else o} -> {n}" for k, (o, n) in res.changes.items())


def _conflicts_line(res: Any) -> str:
    return f"  {_when(res.row)}: " + "; ".join(f"kept {k} {o}, the file says {n}" for k, (o, n) in res.conflicts.items())


def _undo_hint(undo: Path | None) -> None:
    if undo is not None:
        _say(f"undo with: garmin-coach body restore {undo.name}")


@body_cli.command("import")
def body_import(
    file: Annotated[Path | None, typer.Argument(help="A copy of the log, a spreadsheet with its columns, or "
                                                     "Withings' weight export (weight.csv).")] = None,
    from_garmin: Annotated[bool, typer.Option("--from-garmin", help="Copy the weigh-ins of the local Garmin cache "
                                                                    "for the days the log does not have.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would change, write nothing.")] = False,
    skip_invalid: Annotated[bool, typer.Option("--skip-invalid", help="Import the valid rows of a file that also "
                                                                      "has invalid ones.")] = False,
    overwrite: Annotated[bool, typer.Option("--overwrite", help="A copy of the log: apply its values where they "
                                                                "differ from the log (default: only add weigh-ins "
                                                                "and fill empty values).")] = False,
) -> None:
    """Merge weigh-ins into the body log. Safe to repeat: weigh-ins already there are reported as unchanged.
    A copy of the log only adds weigh-ins and fills empty values unless --overwrite is given; Withings' export
    updates the weigh-ins it holds. Offline: reads the file or the local cache, never Garmin or Withings."""
    from . import body as body_m
    from .clock import local_today
    from .settings import ProfileUnavailable

    if (file is None) == (not from_garmin):
        _say("give a FILE or --from-garmin (one of the two)", style="red", stderr=True)
        raise typer.Exit(2)
    if overwrite and from_garmin:
        _say("--overwrite applies to a copy of the log, not to --from-garmin", style="red", stderr=True)
        raise typer.Exit(2)
    a = _app()
    now = a.clock()
    today = local_today(now)
    try:
        if from_garmin:
            imp = body_m.from_garmin(a.conn, body_m.load_body_log(a.paths, today), today)
            what = "Garmin cache"
        else:
            assert file is not None
            imp = body_m.read_import(file, today)
            what = str(file)
        if overwrite and imp.kind != "body-log":
            _say("--overwrite applies to a copy of the log only: Withings' export always updates the weigh-ins it "
                 "holds", style="red", stderr=True)
            raise typer.Exit(2)
        if imp.invalid and not skip_invalid:
            for line in imp.invalid[:10]:
                _say(f"  {line}", stderr=True)
            if len(imp.invalid) > 10:
                _say(f"  ... and {len(imp.invalid) - 10} more", stderr=True)
            _say(f"{len(imp.invalid)} invalid rows: nothing was written. Fix the file, or pass --skip-invalid to "
                 "import the valid ones.", style="red", stderr=True)
            raise typer.Exit(1)
        fill_only = imp.kind == "body-log" and not overwrite
        res = body_m.add_rows(a.paths, imp.rows, now, keep_backups=a.settings.body.backups, dry_run=dry_run,
                              only_missing_days=from_garmin, fill_only=fill_only)
    except (body_m.BodyLogError, ProfileUnavailable) as exc:
        _say(str(exc), style="red", stderr=True)
        raise typer.Exit(1) from None
    c = res.counts()
    _say(f"{what} ({imp.kind}): {len(imp.rows)} weigh-ins read; added {c['added']}, updated {c['updated']}, "
         f"unchanged {c['unchanged']}" + (f", invalid {len(imp.invalid)} (skipped)" if imp.invalid else ""))
    for line in imp.warnings:
        _say(f"  {line}", style="yellow", stderr=True)
    updated = [r for r in res.results if r.status == "updated"]
    for r in updated[:20]:
        _say(_changes_line(r))
    if len(updated) > 20:
        _say(f"  ... and {len(updated) - 20} more updated")
    conflicts = res.conflicts()
    if conflicts:
        n_values = sum(len(r.conflicts) for r in conflicts)
        _say(f"{n_values} values of the file differ from the log and were kept as they are in the log "
             f"({len(conflicts)} weigh-ins); pass --overwrite to take the file's values:")
        for r in conflicts[:20]:
            _say(_conflicts_line(r))
        if len(conflicts) > 20:
            _say(f"  ... and {len(conflicts) - 20} more weigh-ins")
    if fill_only and c["added"]:
        _say(f"{c['added']} weigh-ins added from the copy: if you had removed some of them, remove them again "
             "(garmin-coach body remove DATE [TIME])")
    if dry_run:
        _say("dry run: nothing was written")
    elif res.written:
        _say(f"written: {a.paths.config_dir / body_m.BODY_LOG_FILE}"
             + (f" (backup: {res.backup.name})" if res.backup else ""))
        if res.recoded:
            _say("the log was not UTF-8 text: it is now saved as UTF-8")
        _undo_hint(res.undo)
        if res.backup is None and a.settings.body.backups > 0:
            _say(f"the local backup could not be saved in {a.paths.backups_dir}: the next write tries again",
                 style="yellow", stderr=True)
    elif not imp.rows:
        _say("nothing to import: " + ("the Garmin cache has no weigh-in for the days the log lacks" if from_garmin
                                      else "the file has no valid weigh-in"))
    elif conflicts:
        _say("nothing to write: the log already has every weigh-in, and its differing values were kept")
    else:
        _say("nothing to write: the log already has every weigh-in")


@body_cli.command("remove")
def body_remove(
    date_: Annotated[str, typer.Argument(metavar="DATE", help="Day of the weigh-in, YYYY-MM-DD.")],
    time_: Annotated[str | None, typer.Argument(metavar="[TIME]", help="HH:MM or HH:MM:SS, needed when the day has "
                                                                      "several weigh-ins.")] = None,
    all_: Annotated[bool, typer.Option("--all", help="Remove every matching weigh-in (without TIME: every weigh-in "
                                                     "of the day), also rows with the same date and time.")] = False,
) -> None:
    """Remove a weigh-in from the body log (a local backup of the previous file is kept)."""
    from . import body as body_m
    from .settings import ProfileUnavailable

    a = _app()
    try:
        res = body_m.remove_row(a.paths, body_m.parse_date(date_), time_, a.clock(),
                                keep_backups=a.settings.body.backups, all_=all_)
    except (body_m.BodyLogError, ProfileUnavailable) as exc:
        _say(str(exc), style="red", stderr=True)
        raise typer.Exit(1) from None
    for removed in res.rows:
        _say(f"removed: {_when(removed)} {body_m.cell(removed, 'weight_kg')} kg ({removed.source})")
    _undo_hint(res.undo)


@body_cli.command("restore")
def body_restore(
    name: Annotated[str | None, typer.Argument(help="Backup to put back (default: the state before the last "
                                                    "write, i.e. the newest copy that differs from the log).")] = None,
    list_: Annotated[bool, typer.Option("--list", help="List the local backups and write nothing.")] = False,
) -> None:
    """Put a local backup of the body log back in place. The current file is backed up first, so a second restore
    undoes the first."""
    from . import body as body_m
    from .settings import ProfileUnavailable

    a = _app()
    if list_:
        backups = body_m.list_backups(a.paths)
        if not backups:
            _say(f"no backups in {a.paths.backups_dir}")
            return
        for p in reversed(backups):
            try:
                log = body_m.parse_text(body_m.decode(p.read_bytes())[0])
                if log.unreadable:
                    info = f"unreadable ({log.unreadable})"
                else:
                    last = log.last()
                    info = f"{len(log.rows)} weigh-ins" + (f", last {last.date.isoformat()}" if last else "")
            except (OSError, UnicodeDecodeError):
                info = "unreadable"
            _say(f"{p.name}  {info}")
        return
    try:
        res = body_m.restore(a.paths, name, a.clock(), keep_backups=a.settings.body.backups)
    except (body_m.BodyLogError, ProfileUnavailable) as exc:
        _say(str(exc), style="red", stderr=True)
        raise typer.Exit(1) from None
    target = a.paths.config_dir / body_m.BODY_LOG_FILE
    if res.already:
        _say(f"{res.src.name} is already in place: {len(res.log.rows)} weigh-ins in {target}")
        return
    which = ", the state before the last write" if res.before_last_write else ""
    _say(f"restored {res.src.name}{which}: {len(res.log.rows)} weigh-ins in {target}")
    _undo_hint(res.undo)


@install_cli.command("claude-desktop")
def install_desktop(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the resulting config instead of writing it.")] = False,
) -> None:
    """Add garmin-coach to claude_desktop_config.json (absolute paths, other servers kept, backup written)."""
    from .install import InstallError, install_claude_desktop

    try:
        res = install_claude_desktop(REPO_ROOT, dry_run=dry_run)
    except InstallError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    if dry_run:
        # Only our entry: other servers' entries may carry their own secrets in `env`.
        _utf8_stdout()
        servers = res.config["mcpServers"]
        print(json.dumps({"mcpServers": {"garmin-coach": servers["garmin-coach"]}}, indent=2))
        others = sorted(k for k in servers if k != "garmin-coach")
        err.print(f"(dry run) would write {res.path}" + (f", keeping: {', '.join(others)}" if others else ""))
        return
    if not res.changed:
        err.print(f"already registered in {res.path}")
    else:
        err.print(f"registered in {res.path}" + (f" (backup: {res.backup.name})" if res.backup else ""))
    err.print("Next: quit Claude Desktop completely (Windows: also from the tray; macOS: Cmd+Q) and start it "
              "again. Optionally create a Project and paste as its instructions the output of: garmin-coach context "
              "show instructions --offline. Then ask \"How should I train today?\"")


@install_cli.command("claude-code")
def install_code(
    scope: Annotated[str, typer.Option(help="user (every folder) | local | project")] = "user",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the `claude mcp add` command only.")] = False,
) -> None:
    """Run `claude mcp add` for garmin-coach. Inside this repo Claude Code already uses the committed .mcp.json."""
    from .install import InstallError, install_claude_code

    try:
        cmd = install_claude_code(REPO_ROOT, scope, dry_run=dry_run)
    except InstallError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    print(" ".join(cmd) if dry_run else f"registered with scope '{scope}': {' '.join(cmd[:7])} ...")


def main() -> None:
    app_cli()


if __name__ == "__main__":
    main()
