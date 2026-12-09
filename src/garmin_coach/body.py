"""The body log: weight and body-composition history in ``body-log.csv`` of the profile folder (docs/PLAN-BODY.md).

One row per weigh-in, shared between machines with the rest of the profile (D-085). It is filled by the coach
(``log_weigh_ins``), the CLI (``garmin-coach body add``) or an import (a copy of the log, Withings' weight export,
the weigh-ins already in the Garmin cache); garmin-coach never contacts Withings. Pure module: no MCP imports, no
network (``from_garmin`` and ``weigh_ins``, the accessor every consumer reads weight through, read the local cache
through the connection they are given).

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
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .secrets import redact
from .settings import BODY_LOG_FILE, Paths

if TYPE_CHECKING:
    from .athlete import Inputs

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
REPLACE_ATTEMPTS, REPLACE_WAIT_S = 6, 0.05  # replacing the log on Windows while something else holds it open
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
    invalid: list[str] = field(default_factory=list)  # one line per unreadable row ("riga N non valida (...)")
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
    backup: Path | None = None  # the local copy of the file just written
    last: BodyRow | None = None  # the newest weigh-in of the log after the merge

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


def parse_text(text: str, today: dt.date | None = None, *,
               records: list[list[str]] | None = None,
               start: int | None = None) -> BodyLog:
    """The log from the text of the file (BOM already removed). Never raises.
    When ``records`` and ``start`` are given (already parsed by the caller), the text is only used for the
    delimiter-sniffing line; this avoids parsing the CSV twice during an import."""
    log = BodyLog(exists=True)
    if not text.strip():
        return log
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = ";" if first.count(";") > first.count(",") else ","
    try:
        if records is None:
            records = list(csv.reader(io.StringIO(text, newline=""), delimiter=delim))
    except csv.Error as exc:
        log.unreadable = f"CSV non valido ({exc})"
        log.problems.append(f"{BODY_LOG_FILE} non valido ({log.unreadable}): correggerlo a mano")
        return log
    # A record's 1-based position is its line number (csv yields [] for a blank line); only a quoted cell holding a
    # line break would shift it, and the writer never produces one.
    if start is None:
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
    invalid = log.invalid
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
    """Rule 2 of §2.3: same day, weights within 0.05 kg, and either one time missing (a dictated weight) or the
    times within 2 minutes **from two different sources**. Two timed readings of one source are two weigh-ins:
    stepping on the scale twice in a row gives two rows in Withings' export (seen in the owner's data), and only the
    same reading arriving by two paths (the chat and the export) can carry slightly different times."""
    if a.date != n.date or abs(a.weight_kg - n.weight_kg) > MERGE_WEIGHT_KG + 1e-9:
        return False
    if not a.time or not n.time:
        return True
    return a.source != n.source and abs(_minutes(a.time) - _minutes(n.time)) <= MERGE_MINUTES


def _merge(stored: BodyRow, n: BodyRow) -> dict[str, list[Any]]:
    """Each non-empty value of ``n`` replaces the stored one; returns what changed as [old, new].

    The ``source`` alone is not a change: the same weigh-in recorded from the chat (``withings``) and found again in
    the monthly export (``withings-export``) stays ``unchanged``. When another value changes, the source follows the
    row that brought it, unless only the ``note`` changed."""
    changes: dict[str, list[Any]] = {}
    if n.time and n.time != stored.time and (not stored.time or _minutes(n.time) < _minutes(stored.time)):
        changes["time"] = [stored.time, n.time]
        stored.time = n.time
    for name in (*MEASURES, "note"):
        new = getattr(n, name)
        old = getattr(stored, name)
        if new is not None and new != old:
            changes[name] = [old, new]
            setattr(stored, name, new)
    for k, v in n.extra.items():
        if v.strip() and stored.extra.get(k) != v:
            changes[k] = [stored.extra.get(k), v]
            stored.extra[k] = v
    # A note alone says nothing about where the measures came from: dictated in the chat for a weigh-in read from
    # the scale's account, it must not turn a `withings` row into a `manual` one (D-101).
    if set(changes) - {"note"} and n.source != stored.source:
        changes["source"] = [stored.source, n.source]
        stored.source = n.source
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
        # On Windows the replace fails while anything else has the file open for a moment (an antivirus scan, the
        # sync client of the shared folder, a reader): seen as an intermittent PermissionError with concurrent
        # writers. A few short retries; the last error is raised as before.
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_WAIT_S)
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


@contextmanager
def _locked(paths: Paths) -> Iterator[Path]:
    """The path of the log to write, held under the thread lock and the cross-process file lock. Raises
    ``ProfileUnavailable`` (linked folder not reachable) before taking the lock, ``BodyLogError`` when busy."""
    from filelock import FileLock, Timeout  # lazy: loading the log must stay cheap

    path = paths.writable_config_dir() / BODY_LOG_FILE
    paths.home.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        lock = FileLock(str(paths.home / LOCK_FILE), thread_local=False, is_singleton=False)
        try:
            lock.acquire(timeout=LOCK_TIMEOUT_S, poll_interval=0.05)
        except Timeout:
            raise BodyLogError(f"{BODY_LOG_FILE} is being written by another process: retry") from None
        try:
            yield path
        finally:
            lock.release()


def _load_for_write(paths: Paths, today: dt.date) -> BodyLog:
    log = load_body_log(paths, today)
    if log.unreadable:
        raise BodyLogError(f"{BODY_LOG_FILE} cannot be read ({log.unreadable}): fix it by hand, nothing was written")
    return log


def _same_as_newest_backup(paths: Paths, path: Path) -> bool:
    backups = list_backups(paths)
    try:
        return bool(backups) and backups[-1].read_bytes() == path.read_bytes()
    except OSError:
        return False


def _write_with_backups(paths: Paths, path: Path, text: str, now: dt.datetime, keep_backups: int) -> Path | None:
    """Write the log; the newest local backup is always a copy of what the log holds after the write, so a deleted
    or damaged log can be restored to its last state. The version being replaced is backed up first too, unless it
    is already the newest backup (it changed outside garmin-coach: a hand edit, the other machine)."""
    try:
        if path.exists() and not _same_as_newest_backup(paths, path):
            _backup(paths, path, now, keep_backups)
    except OSError as exc:  # the copy of what is being replaced is the safety net: no write without it
        raise BodyLogError(f"cannot save a backup in {paths.backups_dir} ({type(exc).__name__}): nothing was "
                           "written") from None
    try:
        _write_atomic(path, text)
    except OSError as exc:  # tmp + replace: the old file is still there, whole
        raise BodyLogError(f"cannot write {path} ({type(exc).__name__}): nothing was written") from None
    try:
        return _backup(paths, path, now, keep_backups)
    except OSError:
        return None  # the log is written; the caller says the backup is missing, the next write saves one


def _save(paths: Paths, path: Path, log: BodyLog, now: dt.datetime, keep_backups: int) -> Path | None:
    return _write_with_backups(paths, path, dump(log), now, keep_backups)


def add_rows(paths: Paths, rows: Sequence[BodyRow] | Iterable[BodyRow], now: dt.datetime, *,
             keep_backups: int = 20, dry_run: bool = False, only_missing_days: bool = False) -> AddResult:
    """Merge ``rows`` (already validated with ``make_row``) into the log under a lock; rewrite the file only when
    something changed, after a local backup. ``dry_run`` computes the same result and writes nothing. Raises
    ``ProfileUnavailable`` (linked folder not reachable) and ``BodyLogError`` (unreadable file, lock busy, a failed
    write or backup).

    ``only_missing_days`` (the import from the Garmin cache): a row whose day already has a weigh-in in the log, as
    read under the lock, is left out and reported as unchanged. ``from_garmin`` picks the days before the lock is
    taken; checking again here keeps a weigh-in written meanwhile by another process from getting a duplicate."""
    rows = list(rows)
    today = now.astimezone().date()
    with _locked(paths) as path:
        log = _load_for_write(paths, today)
        present = {r.date for r in log.rows} if only_missing_days else set()
        results = [RowResult("unchanged", r) if r.date in present else merge_into(log, r) for r in rows]
        if dry_run or all(r.status == "unchanged" for r in results):
            return AddResult(results, written=False, last=log.last())
        return AddResult(results, written=True, backup=_save(paths, path, log, now, keep_backups), last=log.last())


def remove_row(paths: Paths, day: dt.date, time: str | None, now: dt.datetime, *, keep_backups: int = 20) -> BodyRow:
    """Remove one weigh-in (after a local backup). Without ``time``: the day's weigh-in without a time, else the
    day's only weigh-in; several candidates are an error that lists their times."""
    t = parse_time(time)
    with _locked(paths) as path:
        log = _load_for_write(paths, now.astimezone().date())
        same_day = [r for r in log.rows if r.date == day]
        if t is not None:
            match = [r for r in same_day if r.time == t]
        else:
            match = [r for r in same_day if not r.time] or same_day
        if not match:
            raise BodyLogError(f"no weigh-in on {day.isoformat()}" + (f" at {t}" if t else ""))
        if len(match) > 1:
            times = ", ".join(r.time or "no time" for r in match)
            raise BodyLogError(f"{len(match)} weigh-ins on {day.isoformat()} ({times}): give the time")
        log.rows.remove(match[0])
        _save(paths, path, log, now, keep_backups)
        return match[0]


def restore(paths: Paths, name: str | None, now: dt.datetime, *, keep_backups: int = 20) -> tuple[Path, BodyLog]:
    """Put a local backup back in place of the log (the newest one without ``name``). The current file, if any, is
    kept as a backup too, so a restore can itself be undone. Returns the backup used and the restored log."""
    backups = list_backups(paths)
    if not backups:
        raise BodyLogError(f"there is no backup of {BODY_LOG_FILE} on this machine ({paths.backups_dir})")
    wanted = backups if name is None else [p for p in backups if p.name == Path(name).name]
    if not wanted:
        raise BodyLogError(f"no backup named {Path(str(name)).name}: see `garmin-coach body restore --list`")
    src = wanted[-1]
    try:
        text = src.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise BodyLogError(f"{src.name} cannot be read ({type(exc).__name__})") from None
    restored = parse_text(text, now.astimezone().date())
    if restored.unreadable:
        raise BodyLogError(f"{src.name} cannot be used ({restored.unreadable})")
    with _locked(paths) as path:
        try:
            if path.exists() and path.read_bytes().decode("utf-8-sig") == text:
                return src, restored  # already in place (same content, maybe different encoding)
        except (OSError, UnicodeDecodeError):
            pass
        _write_with_backups(paths, path, text, now, keep_backups)  # src was read before the rotation could drop it
    return src, restored


def summary(log: BodyLog, today: dt.date) -> dict[str, Any]:
    """The ``body_log`` block of ``status --json`` / ``get_sync_status`` and the doctor line."""
    last = log.last()
    out: dict[str, Any] = {"file": BODY_LOG_FILE, "exists": log.exists, "rows": len(log.rows)}
    if last is not None:
        out["first"] = log.rows[0].date.isoformat()
        out["last"] = {k: v for k, v in last.as_dict().items() if k in ("date", "time", "weight_kg", "source")}
        out["days_since_last"] = (today - last.date).days
    if log.problems:
        out["problems"] = log.problems
    return out


# -- imports (§3) -------------------------------------------------------------------------------------------------
@dataclass
class ImportFile:
    kind: str  # "body-log" | "withings-export" | "garmin"
    rows: list[BodyRow]
    invalid: list[str] = field(default_factory=list)  # "riga N non valida (...)", every one of them


# Withings' weight export (`weight.csv` of the account data export): column names in the account's language, each
# measure with its unit in parentheses. Italian and English are recognised by name, any language by position.
_WITHINGS_NAMES = {
    "date": ("data", "date"),
    "weight_kg": ("peso", "weight"),
    "fat_mass_kg": ("massa grassa", "fat mass"),
    "bone_mass_kg": ("massa ossea", "bone mass"),
    "muscle_mass_kg": ("massa muscolare", "muscle mass"),
    "hydration_kg": ("idratazione", "hydration"),
    "note": ("commenti", "comments"),
}
_WITHINGS_ORDER = ("date", "weight_kg", "fat_mass_kg", "bone_mass_kg", "muscle_mass_kg", "hydration_kg", "note")
_UNIT = re.compile(r"\(\s*([^)]*?)\s*\)\s*$")


def _withings_columns(header: list[str]) -> dict[str, int] | None:
    """Column -> index for a Withings weight export, or None when the header is not one. A unit other than kg
    raises ``BodyLogError``: pounds or stones are never guessed."""
    units = [(m.group(1).lower() if (m := _UNIT.search(h)) else None) for h in header]
    other = sorted({u for u in units if u and u != "kg"})
    if other:
        raise BodyLogError(f"the export uses the unit {other[0]!r}: set kilograms in the Withings app, export again")
    names = [_UNIT.sub("", h).strip().lower() for h in header]
    cols = {key: names.index(n) for key, opts in _WITHINGS_NAMES.items() for n in opts if n in names}
    if "date" in cols and "weight_kg" in cols and units[cols["weight_kg"]] == "kg":
        return cols
    if len(header) == len(_WITHINGS_ORDER) and all(units[i] == "kg" for i in range(1, 6)):
        return dict(zip(_WITHINGS_ORDER, range(len(header)), strict=True))  # same layout, another language
    return None


def _withings_rows(records: list[list[str]], start: int, cols: dict[str, int], today: dt.date | None) -> ImportFile:
    out = ImportFile("withings-export", [])

    def get(rec: list[str], key: str) -> str:
        i = cols.get(key)
        return rec[i].strip() if i is not None and i < len(rec) else ""

    for i in range(start + 1, len(records)):
        rec = records[i]
        if not any(c.strip() for c in rec):
            continue
        stamp = get(rec, "date")
        day, _, clock = stamp.partition(" ")
        try:
            weight_raw = get(rec, "weight_kg")
            weight = parse_number("weight_kg", weight_raw)
            values: dict[str, Any] = {
                "date": day, "time": None if clock.strip() in ("", "00:00", "00:00:00") else clock,
                "weight_kg": weight, "fat_mass_kg": get(rec, "fat_mass_kg"),
                "bone_mass_kg": get(rec, "bone_mass_kg"), "muscle_mass_kg": get(rec, "muscle_mass_kg"),
                "note": get(rec, "note"), "source": "withings-export",
            }
            hydration = get(rec, "hydration_kg").replace(",", ".")
            if hydration:
                try:
                    h = float(hydration)
                except ValueError:
                    raise BodyError("hydration", f"must be a number, got {hydration!r}") from None
                if weight:
                    values["water_pct"] = h / weight * 100  # Withings gives water in kg, the log keeps a percentage
            out.rows.append(make_row(values, today))
        except BodyError as exc:
            out.invalid.append(f"riga {i + 1} non valida ({exc.field}: {exc.reason})")
    return out


def read_import(path: Path, today: dt.date | None = None) -> ImportFile:
    """Read a file to import: the log's own format (a copy, a conflict copy, a spreadsheet with the log's column
    names) or Withings' weight export. Raises ``BodyLogError`` for anything else."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise BodyLogError(f"{path} cannot be read ({type(exc).__name__})") from None
    except UnicodeDecodeError:
        raise BodyLogError(f"{path} is not UTF-8 text") from None
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = ";" if first.count(";") > first.count(",") else ","
    try:
        records = list(csv.reader(io.StringIO(text, newline=""), delimiter=delim))
    except csv.Error as exc:
        raise BodyLogError(f"{path.name} is not a valid CSV file ({exc})") from None
    start = next((i for i, rec in enumerate(records) if any(c.strip() for c in rec)), None)
    if start is None:
        return ImportFile("body-log", [])
    header = [c.strip() for c in records[start]]
    lowered = [h.lower() for h in header]
    if "date" in lowered and "weight_kg" in lowered:
        log = parse_text(text, today, records=records, start=start)
        if log.unreadable:
            raise BodyLogError(f"{path.name} cannot be used ({log.unreadable})")
        return ImportFile("body-log", log.rows, list(log.invalid))
    cols = _withings_columns(header)
    if cols is None:
        raise BodyLogError(f"{path.name} is neither a body log (columns date, weight_kg, ...) nor Withings' weight "
                           f"export (weight.csv); its header is: {','.join(header)[:120]}")
    return _withings_rows(records, start, cols, today)


def _garmin_readings(conn: sqlite3.Connection, today: dt.date | None, tz: dt.tzinfo | None,
                     ) -> Iterator[tuple[int, dt.date, BodyRow | BodyError]]:
    """Every weigh-in of the cache's ``weight`` table, oldest first: (position, day, row or the reason it is not
    valid). Grams become kilograms; Garmin's GMT timestamp becomes local time (``tz``, default this machine's), left
    out when it falls on another day than Garmin's own date (the weigh-in keeps its day, not a wrong time)."""
    for n, r in enumerate(conn.execute("SELECT * FROM weight WHERE date IS NOT NULL ORDER BY ts_gmt"), start=1):
        try:
            day = dt.date.fromisoformat(r["date"])
        except ValueError:
            continue
        time = None
        try:
            stamp = dt.datetime.fromisoformat(r["ts_gmt"])
            local = (stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)).astimezone(tz)
            time = local.strftime("%H:%M") if local.date() == day else None
        except (TypeError, ValueError):
            pass
        try:
            yield n, day, make_row({
                "date": day, "time": time, "weight_kg": None if r["weight_g"] is None else r["weight_g"] / 1000,
                "bmi": r["bmi"], "fat_pct": r["body_fat_pct"],
                "muscle_mass_kg": None if r["muscle_mass_g"] is None else r["muscle_mass_g"] / 1000,
                "water_pct": r["body_water_pct"], "source": "garmin",
            }, today)
        except BodyError as exc:
            yield n, day, exc


def from_garmin(conn: sqlite3.Connection, log: BodyLog, today: dt.date | None = None, *,
                tz: dt.tzinfo | None = None) -> ImportFile:
    """The weigh-ins of the cache's ``weight`` table (what Garmin returned) for the days that have no row in
    ``log``. Write the rows with ``add_rows(..., only_missing_days=True)``."""
    have = {r.date for r in log.rows}
    out = ImportFile("garmin", [])
    for n, day, res in _garmin_readings(conn, today, tz):
        if day in have:
            continue
        if isinstance(res, BodyError):
            out.invalid.append(f"pesata Garmin {n} del {day.isoformat()} non valida ({res.field}: {res.reason})")
        else:
            out.rows.append(res)
    return out


# -- the single accessor (§6) -------------------------------------------------------------------------------------
SOURCE_LOG, SOURCE_GARMIN, SOURCE_ATHLETE = "body-log", "garmin", "athlete.yaml"


def weigh_ins(conn: sqlite3.Connection, inputs: Inputs, start: dt.date | None = None, end: dt.date | None = None,
              ) -> tuple[list[BodyRow], str | None]:
    """The weigh-ins every consumer reads, one source at a time (§1.2.5): the body log when it has a valid row
    (whatever the range), else Garmin's weigh-ins in the cache, else the weight of ``athlete.yaml`` (one row, given
    whatever the range; its day is ``weight_date``, else ``end``), else nothing. Rows oldest first; Garmin readings
    that break the ranges of §2.1 are left out. Reads the local cache only: never a Garmin call.

    A log without a valid row (missing, empty, unreadable, every row broken) is not a source: the next one is used,
    and the log's problems reach the owner through ``Inputs.problems`` (the brief) and ``get_weight``."""

    def wanted(d: dt.date) -> bool:
        return (start is None or d >= start) and (end is None or d <= end)

    if inputs.body.rows:
        return [r for r in inputs.body.rows if wanted(r.date)], SOURCE_LOG
    garmin = [res for _, _, res in _garmin_readings(conn, None, None) if isinstance(res, BodyRow)]
    if garmin:
        return sorted((r for r in garmin if wanted(r.date)), key=lambda r: r.key), SOURCE_GARMIN
    a = inputs.athlete
    if a.weight_kg:
        day = a.weight_date or end or dt.date.today()
        return [BodyRow(date=day, weight_kg=float(a.weight_kg), source="manual")], SOURCE_ATHLETE
    return [], None
