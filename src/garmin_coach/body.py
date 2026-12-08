"""The body log: weight and body-composition history in ``body-log.csv`` of the profile folder (docs/PLAN-BODY.md).

One row per weigh-in, shared between machines with the rest of the profile (D-085). It is filled by the coach
(``log_weigh_ins``), the CLI (``garmin-coach body add``) or an import; garmin-coach never contacts Withings.
Pure module: no MCP imports, no network.

Loading never raises: a missing file is an empty log with no problem; a row that cannot be read is skipped,
reported, and written back on the next save under the same columns, so a save never deletes what a human typed.
A file whose header lacks ``date`` or ``weight_kg``, or that cannot be decoded, is reported and never overwritten.
Writing merges by weigh-in (§2.3), keeps a local backup and replaces the file atomically (§2.4).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import os
import re
import shutil
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .secrets import redact
from .settings import BODY_LOG_FILE, Paths

COLUMNS = ("date", "time", "weight_kg", "fat_pct", "fat_mass_kg", "muscle_mass_kg", "bone_mass_kg", "water_pct",
           "bmi", "visceral_fat", "bmr_kcal", "heart_rate_bpm", "source", "note")
# measure -> (accepted min, accepted max, decimals written)
NUMBERS: dict[str, tuple[float, float, int]] = {
    "weight_kg": (20, 300, 2), "fat_pct": (2, 70, 1), "fat_mass_kg": (0.5, 200, 2), "muscle_mass_kg": (5, 150, 2),
    "bone_mass_kg": (0.5, 10, 2), "water_pct": (20, 85, 1), "bmi": (10, 70, 1), "visceral_fat": (0, 60, 1),
    "bmr_kcal": (500, 5000, 0), "heart_rate_bpm": (25, 220, 0),
}
MEASURES = tuple(NUMBERS)
SOURCES = ("withings", "withings-export", "manual", "garmin")
MAX_NOTE_CHARS = 120
MERGE_WEIGHT_KG = 0.05  # two readings this close on the same day, ...
MERGE_MINUTES = 2  # ... at most this far apart (or one without a time), are the same weigh-in
LOCK_FILE = "body-log.lock"
LOCK_TIMEOUT_S = 15.0
MAX_PROBLEM_LINES = 5
BACKUP_PREFIX = "body-log.bak-"  # the `.bak-` form of profile.unlink: never taken for a sync conflict copy (D-088)
_BACKUP_RE = re.compile(r"^body-log\.bak-(\d{8}-\d{6})(?:-(\d+))?\.csv$")
_DMY = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_TIME = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_THREAD_LOCK = threading.Lock()  # threads of one process; the file lock covers other processes


class BodyLogError(ValueError):
    """The log cannot be written (unreadable file, busy lock); the message is written for the model and the CLI."""


class BodyError(BodyLogError):
    """One weigh-in breaks a rule of §2.1: ``field`` names the column, ``reason`` says why."""

    def __init__(self, field_name: str, reason: str) -> None:
        super().__init__(f"{field_name}: {reason}")
        self.field = field_name
        self.reason = reason


@dataclass
class BodyRow:
    """One weigh-in, values as given (nothing derived is stored)."""

    date: dt.date
    weight_kg: float
    time: str | None = None  # "HH:MM", local wall clock; None when unknown (a dictated weight)
    fat_pct: float | None = None
    fat_mass_kg: float | None = None
    muscle_mass_kg: float | None = None
    bone_mass_kg: float | None = None
    water_pct: float | None = None
    bmi: float | None = None
    visceral_fat: float | None = None
    bmr_kcal: float | None = None
    heart_rate_bpm: float | None = None
    source: str = "manual"
    note: str | None = None
    extra: dict[str, str] = field(default_factory=dict)  # columns garmin-coach does not know, kept as text

    @property
    def key(self) -> tuple[str, str]:
        return self.date.isoformat(), self.time or ""

    @property
    def fat_mass(self) -> float | None:
        """Fat mass in kg: as given, else from the fat percentage."""
        if self.fat_mass_kg is not None:
            return self.fat_mass_kg
        return None if self.fat_pct is None else round(self.weight_kg * self.fat_pct / 100, 2)

    @property
    def fat_ratio(self) -> float | None:
        """Fat percentage: as given, else from the fat mass."""
        if self.fat_pct is not None:
            return self.fat_pct
        return None if self.fat_mass_kg is None else round(self.fat_mass_kg / self.weight_kg * 100, 1)

    @property
    def fat_free_mass_kg(self) -> float | None:
        fm = self.fat_mass
        return None if fm is None else round(self.weight_kg - fm, 2)

    def as_dict(self) -> dict[str, Any]:
        """JSON-able, empty values left out."""
        out: dict[str, Any] = {"date": self.date.isoformat()}
        if self.time:
            out["time"] = self.time
        for name in MEASURES:
            v = getattr(self, name)
            if v is not None:
                out[name] = int(v) if NUMBERS[name][2] == 0 else v
        out["source"] = self.source
        if self.note:
            out["note"] = self.note
        return out


@dataclass
class BodyLog:
    rows: list[BodyRow] = field(default_factory=list)  # valid rows, sorted by date and time
    problems: list[str] = field(default_factory=list)  # Italian lines for Inputs.problems, the brief and doctor
    kept: list[dict[str, str]] = field(default_factory=list)  # unreadable rows by column, written back unchanged
    extra_columns: list[str] = field(default_factory=list)  # unknown header names, in file order
    unreadable: str | None = None  # why the whole file cannot be used: it is then never overwritten
    exists: bool = False

    def last(self) -> BodyRow | None:
        return self.rows[-1] if self.rows else None

    def between(self, start: dt.date, end: dt.date) -> list[BodyRow]:
        return [r for r in self.rows if start <= r.date <= end]


@dataclass
class RowResult:
    status: str  # "added" | "updated" | "unchanged"
    row: BodyRow  # the row as stored after the merge
    changes: dict[str, list[Any]] = field(default_factory=dict)  # column -> [old, new] for "updated"


@dataclass
class AddResult:
    results: list[RowResult]
    written: bool
    backup: Path | None = None

    def counts(self) -> dict[str, int]:
        out = {"added": 0, "updated": 0, "unchanged": 0}
        for r in self.results:
            out[r.status] += 1
        return out


# -- parsing one value --------------------------------------------------------------------------------------------
def parse_date(value: Any) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    s = str(value or "").strip()
    if not s:
        raise BodyError("date", "is required (YYYY-MM-DD)")
    m = _DMY.match(s)
    try:
        if m:
            return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        return dt.date.fromisoformat(s)
    except ValueError:
        raise BodyError("date", f"must be a date as YYYY-MM-DD, got {s!r}") from None


def parse_time(value: Any) -> str | None:
    s = str(value or "").strip()
    if not s:
        return None
    m = _TIME.match(s)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or (m.group(3) and int(m.group(3)) > 59):
        raise BodyError("time", f"must be a time as HH:MM, got {s!r}")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def parse_number(name: str, value: Any) -> float | None:
    """A measure of §2.1: empty -> None; a decimal comma is accepted; out of range -> BodyError."""
    if value is None or isinstance(value, bool):
        if value is None:
            return None
        raise BodyError(name, "must be a number")
    if isinstance(value, int | float):
        f = float(value)
    else:
        s = str(value).strip()
        if not s:
            return None
        if "," in s and "." not in s:
            s = s.replace(",", ".")
        try:
            f = float(s)
        except ValueError:
            raise BodyError(name, f"must be a number, got {s!r}") from None
    lo, hi, nd = NUMBERS[name]
    if not lo <= f <= hi:  # also refuses NaN
        raise BodyError(name, f"{f:g} is outside the accepted range {lo:g}-{hi:g}")
    return round(f, nd)


def _note(value: Any) -> str | None:
    s = " ".join(redact(str(value or "")).split())
    if len(s) > MAX_NOTE_CHARS:
        raise BodyError("note", f"is too long ({len(s)} characters, max {MAX_NOTE_CHARS})")
    return s or None


def make_row(values: Mapping[str, Any], today: dt.date | None = None, *, default_source: str = "manual",
             extra: Mapping[str, str] | None = None, allow_unknown: bool = False) -> BodyRow:
    """Validate one weigh-in given as column -> value (raises ``BodyError``). ``today`` enables the future-date rule;
    unknown keys are an error unless ``allow_unknown`` (the loader passes them in ``extra`` instead)."""
    if not allow_unknown:
        for k in values:
            if k not in COLUMNS:
                raise BodyError(str(k), "unknown column")
    d = parse_date(values.get("date"))
    if today is not None and d > today:
        raise BodyError("date", "must not be in the future")
    weight = parse_number("weight_kg", values.get("weight_kg"))
    if weight is None:
        raise BodyError("weight_kg", "is required")
    source = str(values.get("source") or "").strip().lower() or default_source
    if source not in SOURCES:
        raise BodyError("source", f"must be one of {', '.join(SOURCES)}, got {source!r}")
    row = BodyRow(date=d, weight_kg=weight, time=parse_time(values.get("time")), source=source,
                  note=_note(values.get("note")), extra=dict(extra or {}))
    for name in MEASURES[1:]:
        setattr(row, name, parse_number(name, values.get(name)))
    return row


# -- the file -----------------------------------------------------------------------------------------------------
def _fmt(v: float | None, nd: int) -> str:
    if v is None:
        return ""
    s = f"{round(v, nd):.{nd}f}"
    return s.rstrip("0").rstrip(".") if nd else s


def cell(row: BodyRow, col: str) -> str:
    if col == "date":
        return row.date.isoformat()
    if col == "time":
        return row.time or ""
    if col in NUMBERS:
        return _fmt(getattr(row, col), NUMBERS[col][2])
    return getattr(row, col) or ""


def _sort_key(row: BodyRow) -> tuple[str, str]:
    return row.key


def parse_text(text: str, today: dt.date | None = None) -> BodyLog:
    """The log from the text of the file (BOM already removed). Never raises."""
    log = BodyLog(exists=True)
    if not text.strip():
        return log
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = ";" if first.count(";") > first.count(",") else ","
    try:
        records = list(csv.reader(io.StringIO(text, newline=""), delimiter=delim))
    except csv.Error as exc:
        log.unreadable = f"CSV non valido ({exc})"
        log.problems.append(f"{BODY_LOG_FILE} non valido ({log.unreadable}): correggerlo a mano")
        return log
    # A record's 1-based position is its line number (csv yields [] for a blank line); only a quoted cell holding a
    # line break would shift it, and the writer never produces one.
    start = next((i for i, rec in enumerate(records) if any(c.strip() for c in rec)), None)
    if start is None:
        return log
    names = [c.strip() for c in records[start]]
    canon = [n.lower() if n.lower() in COLUMNS else n for n in names]
    if "date" not in canon or "weight_kg" not in canon or len(set(canon)) != len(canon) or "" in canon:
        log.unreadable = "intestazione non valida: servono le colonne date e weight_kg, senza nomi ripetuti o vuoti"
        log.problems.append(f"{BODY_LOG_FILE} non valido ({log.unreadable})")
        return log
    log.extra_columns = [n for n in canon if n not in COLUMNS]
    invalid: list[str] = []
    for i in range(start + 1, len(records)):
        rec = records[i]
        if not any(c.strip() for c in rec):
            continue
        if len(rec) > len(canon):  # surplus cells go back into the last column, so nothing typed is lost
            rec = [*rec[: len(canon) - 1], delim.join(rec[len(canon) - 1 :])]
        cells = dict(zip(canon, [*rec, *[""] * (len(canon) - len(rec))], strict=True))
        try:
            known = {k: v for k, v in cells.items() if k in COLUMNS}
            extra = {k: v for k, v in cells.items() if k not in COLUMNS}
            log.rows.append(make_row(known, today, extra=extra))
        except BodyError as exc:
            invalid.append(f"riga {i + 1} non valida ({exc.field}: {exc.reason})")
            log.kept.append(cells)
    for msg in invalid[:MAX_PROBLEM_LINES]:
        log.problems.append(f"{BODY_LOG_FILE}: {msg}")
    if len(invalid) > MAX_PROBLEM_LINES:
        log.problems.append(f"{BODY_LOG_FILE}: altre {len(invalid) - MAX_PROBLEM_LINES} righe non valide")
    log.rows.sort(key=_sort_key)
    return log


def load_body_log(paths: Paths, today: dt.date | None = None) -> BodyLog:
    """``body-log.csv`` of the profile folder; never raises. A folder that is not reachable gives an empty log with
    no problem of its own: the profile problem already says it (D-087)."""
    path = paths.config_dir / BODY_LOG_FILE
    try:
        if not path.exists():
            return BodyLog()
        raw = path.read_bytes()
    except OSError as exc:
        why = f"non leggibile ({type(exc).__name__})"
        return BodyLog(problems=[f"{BODY_LOG_FILE} {why}"], unreadable=why, exists=True)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        why = "non leggibile (non è testo UTF-8)"
        return BodyLog(problems=[f"{BODY_LOG_FILE} {why}"], unreadable=why, exists=True)
    return parse_text(text, today)


def dump(log: BodyLog) -> str:
    """The file text: header, valid rows sorted by date and time, then the rows that could not be read."""
    header = [*COLUMNS, *log.extra_columns]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for r in sorted(log.rows, key=_sort_key):
        w.writerow([cell(r, c) for c in COLUMNS] + [r.extra.get(c, "") for c in log.extra_columns])
    for cells in log.kept:
        w.writerow([cells.get(c, "") for c in header])
    return buf.getvalue()


# -- merge --------------------------------------------------------------------------------------------------------
def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _same_weigh_in(a: BodyRow, n: BodyRow) -> bool:
    """Rule 2 of §2.3: same day, weights within 0.05 kg, and one time missing or the times within 2 minutes."""
    if a.date != n.date or abs(a.weight_kg - n.weight_kg) > MERGE_WEIGHT_KG + 1e-9:
        return False
    if not a.time or not n.time:
        return True
    return abs(_minutes(a.time) - _minutes(n.time)) <= MERGE_MINUTES


def _merge(stored: BodyRow, n: BodyRow) -> dict[str, list[Any]]:
    """Each non-empty value of ``n`` replaces the stored one; returns what changed as [old, new]."""
    changes: dict[str, list[Any]] = {}
    if n.time and n.time != stored.time and (not stored.time or _minutes(n.time) < _minutes(stored.time)):
        changes["time"] = [stored.time, n.time]
        stored.time = n.time
    for name in (*MEASURES, "source", "note"):
        new = getattr(n, name)
        old = getattr(stored, name)
        if new is not None and new != old:
            changes[name] = [old, new]
            setattr(stored, name, new)
    for k, v in n.extra.items():
        if v.strip() and stored.extra.get(k) != v:
            changes[k] = [stored.extra.get(k), v]
            stored.extra[k] = v
    return changes


def merge_into(log: BodyLog, n: BodyRow) -> RowResult:
    """Add one weigh-in to ``log`` in memory (§2.3): same key, else the same weigh-in under another key, else new."""
    match = next((r for r in log.rows if r.key == n.key), None)
    if match is None:
        match = next((r for r in log.rows if _same_weigh_in(r, n)), None)
    if match is None:
        row = replace(n, extra=dict(n.extra))
        log.rows.append(row)
        log.rows.sort(key=_sort_key)
        for k in n.extra:
            if k not in log.extra_columns:
                log.extra_columns.append(k)
        return RowResult("added", row)
    changes = _merge(match, n)
    for k in n.extra:
        if k not in log.extra_columns:
            log.extra_columns.append(k)
    log.rows.sort(key=_sort_key)
    return RowResult("updated" if changes else "unchanged", match, changes)


# -- writing ------------------------------------------------------------------------------------------------------
def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _backup_key(name: str) -> tuple[str, int] | None:
    m = _BACKUP_RE.match(name)
    return None if m is None else (m.group(1), int(m.group(2) or 1))


def list_backups(paths: Paths) -> list[Path]:
    """Local backups of the log, oldest first."""
    try:
        found = [p for p in paths.backups_dir.iterdir() if p.is_file() and _backup_key(p.name)]
    except OSError:
        return []
    return sorted(found, key=lambda p: _backup_key(p.name) or ("", 0))


def _backup(paths: Paths, src: Path, now: dt.datetime, keep: int) -> Path | None:
    if keep <= 0:
        return None
    paths.backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    # Two writes in the same second: number after the highest one, never into a name the rotation freed (that
    # name would sort as the oldest and be deleted at once).
    used = [k[1] for p in list_backups(paths) if (k := _backup_key(p.name)) and k[0] == stamp]
    n = max(used) + 1 if used else 1
    dst = paths.backups_dir / (f"{BACKUP_PREFIX}{stamp}.csv" if n == 1 else f"{BACKUP_PREFIX}{stamp}-{n}.csv")
    shutil.copy2(src, dst)
    for old in list_backups(paths)[:-keep]:
        old.unlink(missing_ok=True)
    return dst


def add_rows(paths: Paths, rows: Sequence[BodyRow] | Iterable[BodyRow], now: dt.datetime, *,
             keep_backups: int = 20) -> AddResult:
    """Merge ``rows`` (already validated with ``make_row``) into the log under a lock; rewrite the file only when
    something changed, after a local backup. Raises ``ProfileUnavailable`` (linked folder not reachable) and
    ``BodyLogError`` (unreadable file, lock busy)."""
    from filelock import FileLock, Timeout  # lazy: loading the log must stay cheap

    rows = list(rows)
    folder = paths.writable_config_dir()
    path = folder / BODY_LOG_FILE
    paths.home.mkdir(parents=True, exist_ok=True)
    today = now.astimezone().date()
    with _THREAD_LOCK:
        lock = FileLock(str(paths.home / LOCK_FILE), thread_local=False, is_singleton=False)
        try:
            lock.acquire(timeout=LOCK_TIMEOUT_S, poll_interval=0.05)
        except Timeout:
            raise BodyLogError(f"{BODY_LOG_FILE} is being written by another process: retry") from None
        try:
            log = load_body_log(paths, today)
            if log.unreadable:
                raise BodyLogError(f"{BODY_LOG_FILE} cannot be read ({log.unreadable}): fix it by hand, nothing "
                                   "was written")
            results = [merge_into(log, r) for r in rows]
            if all(r.status == "unchanged" for r in results):
                return AddResult(results, written=False)
            backup = _backup(paths, path, now, keep_backups) if path.exists() else None
            _write_atomic(path, dump(log))
            return AddResult(results, written=True, backup=backup)
        finally:
            lock.release()
