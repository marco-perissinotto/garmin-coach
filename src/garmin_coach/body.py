"""The body log: weight and body-composition history in ``body-log.csv`` of the profile folder (docs/BODY.md).

One row per weigh-in, shared between machines with the rest of the profile (D-085). It is filled by the coach
(``log_weigh_ins``), the CLI (``garmin-coach body add``) or an import (a copy of the log, Withings' weight export,
the weigh-ins already in the Garmin cache); garmin-coach never contacts Withings. Pure module: no MCP imports, no
network (``from_garmin`` and ``weigh_ins``, the accessor every consumer reads weight through, read the local cache
through the connection they are given).

Loading never raises: a missing file is an empty log with no problem; a row that cannot be read is skipped,
reported, and written back on the next save under the same columns, so a save never deletes what a human typed.
A file whose header lacks ``date`` or ``weight_kg``, or that cannot be decoded, is reported and never overwritten.
Writing merges by weigh-in (docs/BODY.md, "Merge"), keeps a local backup and replaces the file atomically
("Writing").

``BodyRow.time`` is ``None`` (unknown), ``"HH:MM"`` or ``"HH:MM:SS"``: the seconds are kept exactly when the source
gives them (Withings' export always does, ``:00`` included), so two readings of one source in the same minute are two
rows. Both forms sort correctly as text ("07:00" < "07:00:10" < "07:01").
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
from decimal import ROUND_HALF_UP, Decimal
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
WATER_KG_KEY = "water_kg"  # input only (chat, CLI): converted to water_pct like the export's hydration, never stored
SOURCES = ("withings", "withings-export", "manual", "garmin")
MAX_NOTE_CHARS = 120
# Replacing the log on Windows fails while anything else holds it open (another process reading it, an antivirus,
# the sync client): retried with exponential backoff, 0.016 s doubling, about 2 s in total over 8 attempts.
REPLACE_ATTEMPTS, REPLACE_WAIT_S = 8, 0.016
MERGE_WEIGHT_KG = 0.05  # two readings this close on the same day, ...
MERGE_MINUTES = 2  # ... at most this far apart (or one without a time), are the same weigh-in
LOCK_FILE = "body-log.lock"
LOCK_TIMEOUT_S = 15.0
MAX_PROBLEM_LINES = 5
BACKUP_PREFIX = "body-log.bak-"  # the `.bak-` form of profile.unlink: never taken for a sync conflict copy (D-088)
DAILY_BACKUP_DAYS = 30  # beyond the newest `body.backups` copies, the last copy of each of these previous days
FUTURE_TOLERANCE_DAYS = 1  # a stored row up to tomorrow is normal (the other machine a time zone ahead)
_BACKUP_RE = re.compile(r"^body-log\.bak-(\d{8}-\d{6})(Z)?(?:-(\d+))?\.csv$")  # Z: UTC (new); none: local (old)
_DMY = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_TIME = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
# Threads of one process, readers included (re-entrant: the writer reloads the log while holding it); the file
# lock covers other processes.
_THREAD_LOCK = threading.RLock()


class BodyLogError(ValueError):
    """The log cannot be written (unreadable file, busy lock); the message is written for the model and the CLI."""


class BodyError(BodyLogError):
    """One weigh-in breaks a rule of "Format" (docs/BODY.md): ``field`` names the column, ``reason`` says why."""

    def __init__(self, field_name: str, reason: str) -> None:
        super().__init__(f"{field_name}: {reason}")
        self.field = field_name
        self.reason = reason


@dataclass
class BodyRow:
    """One weigh-in, values as given (nothing derived is stored)."""

    date: dt.date
    weight_kg: float
    time: str | None = None  # "HH:MM" or "HH:MM:SS", local wall clock; None when unknown (a dictated weight)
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
    # decimals of each measure as it was given ("72.4" -> 1): a less precise reading is not a correction ("Merge")
    decimals: dict[str, int] = field(default_factory=dict, compare=False, repr=False)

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
class KeptRow:
    """A row that could not be read, written back as typed: its cells by column, plus any surplus cells."""

    cells: dict[str, str]
    surplus: list[str] = field(default_factory=list)


@dataclass
class BodyLog:
    rows: list[BodyRow] = field(default_factory=list)  # valid rows, sorted by date and time
    problems: list[str] = field(default_factory=list)  # Italian lines for Inputs.problems, the brief and doctor
    kept: list[KeptRow] = field(default_factory=list)  # unreadable rows, written back unchanged
    invalid: list[tuple[int, str, str]] = field(default_factory=list)  # (line, field, reason) of each kept row
    extra_columns: list[str] = field(default_factory=list)  # unknown header names, in file order
    unreadable: str | None = None  # why the whole file cannot be used: it is then never overwritten
    exists: bool = False
    encoding: str = "utf-8"  # "cp1252" when read as Excel's plain CSV: the next write saves it as UTF-8

    def last(self) -> BodyRow | None:
        return self.rows[-1] if self.rows else None

    def between(self, start: dt.date, end: dt.date) -> list[BodyRow]:
        return [r for r in self.rows if start <= r.date <= end]


@dataclass
class RowResult:
    status: str  # "added" | "updated" | "unchanged"
    row: BodyRow  # the row as stored after the merge
    changes: dict[str, list[Any]] = field(default_factory=dict)  # column -> [old, new] for "updated"
    conflicts: dict[str, list[Any]] = field(default_factory=dict)  # fill-only: column -> [kept, offered]


@dataclass
class AddResult:
    results: list[RowResult]
    written: bool
    backup: Path | None = None  # the local copy of the file just written
    last: BodyRow | None = None  # the newest weigh-in of the log after the merge
    undo: Path | None = None  # the local copy of the file as it was before this write (restore it to undo)
    recoded: bool = False  # the file was not UTF-8 and was saved as UTF-8

    def counts(self) -> dict[str, int]:
        out = {"added": 0, "updated": 0, "unchanged": 0}
        for r in self.results:
            out[r.status] += 1
        return out

    def conflicts(self) -> list[RowResult]:
        return [r for r in self.results if r.conflicts]


@dataclass
class RemoveResult:
    rows: list[BodyRow]  # removed, in log order
    undo: Path | None = None


@dataclass
class Restored:
    src: Path  # the backup put back
    log: BodyLog  # what it holds
    already: bool = False  # the log already had that content: nothing was written
    before_last_write: bool = False  # no name given and the newest copy equalled the log: an earlier one was used
    undo: Path | None = None  # the copy of the log as it was before the restore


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
    """``HH:MM`` or ``HH:MM:SS`` as given (zero-padded hours); the seconds are kept only when given."""
    s = str(value or "").strip()
    if not s:
        return None
    m = _TIME.match(s)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or (m.group(3) and int(m.group(3)) > 59):
        raise BodyError("time", f"must be a time as HH:MM or HH:MM:SS, got {s!r}")
    return f"{int(m.group(1)):02d}:{m.group(2)}" + (f":{m.group(3)}" if m.group(3) else "")


def time_seconds(t: str) -> int:
    """Seconds since midnight of ``HH:MM`` (seconds taken as 0) or ``HH:MM:SS``."""
    h, m, *s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + (int(s[0]) if s else 0)


def _has_seconds(t: str) -> bool:
    return t.count(":") == 2


def _minute(t: str) -> int:
    """Minutes since midnight, seconds ignored."""
    return time_seconds(t) // 60


def parse_number(name: str, value: Any) -> float | None:
    """A measure of "Format" (docs/BODY.md): empty -> None; a decimal comma is accepted; out of range -> BodyError."""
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


def _given_decimals(value: Any) -> int | None:
    """How many decimals a value was given with ("72.40" -> 2, 72.4 -> 1, 72 -> 0); None when unknown."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return 0
    if isinstance(value, float):
        s = repr(value)
        if "e" in s.lower() or not s.replace(".", "").replace("-", "").isdigit():
            return None
    else:
        s = str(value).strip()
        if "," in s and "." not in s:
            s = s.replace(",", ".")
    _, dot, frac = s.partition(".")
    return len(frac) if dot else 0


def _note(value: Any, *, truncate: bool = False) -> str | None:
    s = " ".join(redact(str(value or "")).split())
    if len(s) > MAX_NOTE_CHARS:
        if not truncate:
            raise BodyError("note", f"is too long ({len(s)} characters, max {MAX_NOTE_CHARS})")
        s = s[: MAX_NOTE_CHARS - 1].rstrip() + "…"
    return s or None


def water_pct_from_kg(water_kg: float, weight_kg: float) -> float:
    """Body water in kg (as the scale's account and Withings' export show it) as a percentage of the weight, not yet
    rounded: ``make_row`` rounds it, so a weigh-in typed from the chat and the same one in the export agree."""
    return water_kg / weight_kg * 100


def _water_pct_from_input(raw: Any, weight: float, water_pct: Any) -> float:
    """The ``water_kg`` input key of ``make_row`` converted to ``water_pct``; every refusal names ``water_kg``."""
    if water_pct is not None and str(water_pct).strip():
        raise BodyError(WATER_KG_KEY, "and water_pct are the same measure: send only one of them")
    try:
        kg = float(str(raw).strip().replace(",", "."))
    except ValueError:
        raise BodyError(WATER_KG_KEY, f"must be a number, got {raw!r}") from None
    if not 0 < kg < weight:  # also refuses NaN
        raise BodyError(WATER_KG_KEY, f"{kg:g} must be more than 0 and less than the weight ({weight:g} kg)")
    pct = water_pct_from_kg(kg, weight)
    lo, hi, _ = NUMBERS["water_pct"]
    if not lo <= pct <= hi:
        raise BodyError(WATER_KG_KEY, f"{kg:g} kg of {weight:g} kg is {pct:.1f} %, outside the accepted water range "
                                      f"{lo:g}-{hi:g} %")
    return pct


def make_row(values: Mapping[str, Any], today: dt.date | None = None, *, default_source: str = "manual",
             extra: Mapping[str, str] | None = None, allow_unknown: bool = False,
             truncate_note: bool = False) -> BodyRow:
    """Validate one weigh-in given as column -> value (raises ``BodyError``). ``today`` enables the future-date rule
    (an input rule: loading the stored file never applies it); unknown keys are an error unless ``allow_unknown``
    (the loader passes them in ``extra`` instead). ``truncate_note`` cuts a long note instead of refusing it."""
    if not allow_unknown:
        for k in values:
            if k not in COLUMNS and k != WATER_KG_KEY:
                lean = any(w in str(k).lower() for w in ("lean", "fat_free", "fat-free", "fatfree"))
                raise BodyError(str(k), "is derived from the fat mass and must not be sent" if lean
                                else "unknown column")
    d = parse_date(values.get("date"))
    if today is not None and d > today:
        raise BodyError("date", "must not be in the future")
    weight = parse_number("weight_kg", values.get("weight_kg"))
    if weight is None:
        raise BodyError("weight_kg", "is required")
    water_kg = values.get(WATER_KG_KEY)
    if water_kg is not None and str(water_kg).strip():
        values = {**values, "water_pct": _water_pct_from_input(water_kg, weight, values.get("water_pct"))}
    source = str(values.get("source") or "").strip().lower() or default_source
    if source not in SOURCES:
        raise BodyError("source", f"must be one of {', '.join(SOURCES)}, got {source!r}")
    row = BodyRow(date=d, weight_kg=weight, time=parse_time(values.get("time")), source=source,
                  note=_note(values.get("note"), truncate=truncate_note), extra=dict(extra or {}))
    for name in MEASURES[1:]:
        setattr(row, name, parse_number(name, values.get(name)))
    for name in MEASURES:
        nd = _given_decimals(values.get(name)) if getattr(row, name) is not None else None
        if nd is not None:
            row.decimals[name] = nd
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


def decode(raw: bytes) -> tuple[str, str]:
    """(text, encoding): UTF-8 (a BOM is accepted), else Windows-1252, the encoding of Excel's plain "CSV" save on
    Windows. Raises ``UnicodeDecodeError`` when neither applies."""
    try:
        return raw.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252"), "cp1252"


def _sniff(text: str) -> str:
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    return ";" if first.count(";") > first.count(",") else ","


def parse_text(text: str, today: dt.date | None = None, *,
               records: list[list[str]] | None = None,
               start: int | None = None) -> BodyLog:
    """The log from the text of the file (BOM already removed). Never raises.

    ``today`` only reports rows dated after tomorrow: the future-date rule is an input rule, a stored row is never
    refused for its date (the other machine, a time zone ahead, may have written tomorrow's weigh-in).
    When ``records`` and ``start`` are given (already parsed by the caller), the text is only used for the
    delimiter-sniffing line; this avoids parsing the CSV twice during an import."""
    log = BodyLog(exists=True)
    if not text.strip():
        return log
    delim = _sniff(text)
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
    width = len(canon)
    future: list[str] = []
    for i in range(start + 1, len(records)):
        rec = records[i]
        if not any(c.strip() for c in rec):
            continue
        surplus = rec[width:]
        cells = dict(zip(canon, [*rec[:width], *[""] * (width - len(rec))], strict=True))
        try:
            known = {k: v for k, v in cells.items() if k in COLUMNS}
            extra = {k: v for k, v in cells.items() if k not in COLUMNS}
            if surplus:
                # More cells than columns: only an unquoted comma inside the note (the last column) is recovered,
                # when every other cell is valid and the source column holds a source. Anything else (a decimal
                # comma without quotes shifts every cell after it) is reported and kept as typed.
                if canon[-1] != "note" or known.get("source", "").strip().lower() not in SOURCES:
                    raise BodyError("cells", f"{len(rec)} cells for {width} columns: quote a value that holds a "
                                             "comma, or use ; as the separator")
                row = make_row({**known, "note": delim.join([known["note"], *surplus])}, extra=extra)
            else:
                row = make_row(known, extra=extra)
        except BodyError as exc:
            log.invalid.append((i + 1, exc.field, exc.reason))
            log.kept.append(KeptRow(cells, list(surplus)))
            continue
        log.rows.append(row)
        if today is not None and row.date > today + dt.timedelta(days=FUTURE_TOLERANCE_DAYS):
            future.append(f"{BODY_LOG_FILE}: riga {i + 1} ha una data nel futuro ({row.date.isoformat()})")
    for line, fld, reason in log.invalid[:MAX_PROBLEM_LINES]:
        log.problems.append(f"{BODY_LOG_FILE}: riga {line} non valida ({fld}: {reason})")
    if len(log.invalid) > MAX_PROBLEM_LINES:
        log.problems.append(f"{BODY_LOG_FILE}: altre {len(log.invalid) - MAX_PROBLEM_LINES} righe non valide")
    log.problems.extend(future[:MAX_PROBLEM_LINES])
    log.rows.sort(key=_sort_key)
    return log


def read_log_bytes(paths: Paths) -> bytes | None:
    """The log's bytes, read under the in-process lock (a reader holding the file open makes the writer's replace
    fail on Windows); None when there is no file. Raises ``OSError``."""
    path = paths.config_dir / BODY_LOG_FILE
    with _THREAD_LOCK:
        if not path.exists():
            return None
        return path.read_bytes()


def load_body_log(paths: Paths, today: dt.date | None = None) -> BodyLog:
    """``body-log.csv`` of the profile folder; never raises. A folder that is not reachable gives an empty log with
    no problem of its own: the profile problem already says it (D-087)."""
    try:
        raw = read_log_bytes(paths)
    except OSError as exc:
        why = f"non leggibile ({type(exc).__name__})"
        return BodyLog(problems=[f"{BODY_LOG_FILE} {why}"], unreadable=why, exists=True)
    if raw is None:
        return BodyLog()
    try:
        text, encoding = decode(raw)
    except UnicodeDecodeError:
        why = "non leggibile: non è testo UTF-8; salvarlo dal foglio di calcolo come «CSV UTF-8»"
        return BodyLog(problems=[f"{BODY_LOG_FILE} {why}"], unreadable=why, exists=True)
    log = parse_text(text, today)
    log.encoding = encoding
    if encoding != "utf-8" and not log.unreadable:
        log.problems.insert(0, f"{BODY_LOG_FILE} non è in UTF-8 (letto come Windows-1252, il «CSV» di Excel): "
                               "sarà salvato in UTF-8 alla prossima scrittura")
    return log


def dump(log: BodyLog) -> str:
    """The file text: header, valid rows sorted by date and time, then the rows that could not be read."""
    header = [*COLUMNS, *log.extra_columns]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for r in sorted(log.rows, key=_sort_key):
        w.writerow([cell(r, c) for c in COLUMNS] + [r.extra.get(c, "") for c in log.extra_columns])
    for k in log.kept:
        w.writerow([k.cells.get(c, "") for c in header] + k.surplus)
    return buf.getvalue()


# -- merge --------------------------------------------------------------------------------------------------------
def _agrees(old: float, new: float, given: int | None, nd: int) -> bool:
    """``new`` is ``old`` read with fewer decimals (72.4 for a stored 72.43): not a correction. Only the correct
    rounding counts (half away from zero, on the shortest decimal form: a stored 72.45 is 72.5, not 72.4). Whole
    numbers are never taken as a rounding."""
    if given is None or not 1 <= given < nd:
        return False
    rounded = Decimal(repr(float(old))).quantize(Decimal(1).scaleb(-given), rounding=ROUND_HALF_UP)
    return abs(float(rounded) - new) < 1e-9


def _same_value(stored: BodyRow, n: BodyRow, name: str) -> bool:
    old, new = getattr(stored, name), getattr(n, name)
    if old is None or new is None:
        return old is new
    return abs(old - new) < 1e-9 or _agrees(old, new, n.decimals.get(name), NUMBERS[name][2])


def _same_weigh_in(a: BodyRow, n: BodyRow) -> bool:
    """Rule 2 of "Merge" (docs/BODY.md): same day, weights within 0.05 kg, and either one time missing (a dictated
    weight) or the times within 2 minutes (seconds ignored) **from two different sources**. Two timed readings of
    one source are two weigh-ins: stepping on the scale twice in a row gives two rows in Withings' export (seen in
    the owner's data), and only the same reading arriving by two paths (the chat and the export) can carry
    different times."""
    if a.date != n.date or abs(a.weight_kg - n.weight_kg) > MERGE_WEIGHT_KG + 1e-9:
        return False
    if not a.time or not n.time:
        return True
    return a.source != n.source and abs(_minute(a.time) - _minute(n.time)) <= MERGE_MINUTES


def _seconds_apart(a: BodyRow, n: BodyRow) -> int:
    if not a.time or not n.time:
        return (MERGE_MINUTES + 1) * 60  # after every timed candidate
    return abs(time_seconds(a.time) - time_seconds(n.time))


def _find(day_rows: Sequence[BodyRow], n: BodyRow, claimed: Mapping[int, str | None] | None = None,
          ) -> BodyRow | None:
    """The stored row ``n`` is a reading of, or None: same key; else the same reading stored with or without seconds
    (same source, same minute, same weight: ``HH:MM`` gains its seconds, ``HH:MM:SS`` is kept); else the closest
    rule-2 candidate (exact weight first, then the nearest time, then the nearest weight). ``claimed`` maps a stored
    row (by ``id``) matched earlier in the same batch, through the migration rule or rule 2, to the time of the
    incoming row that matched it: another incoming row with a different time is a different weigh-in, not a
    candidate for that row."""
    for r in day_rows:
        if r.key == n.key:
            return r

    def free(r: BodyRow) -> bool:
        taken = claimed.get(id(r)) if claimed else None
        return not (taken and n.time and taken != n.time)

    def order(r: BodyRow) -> tuple[bool, int, float]:
        return (abs(r.weight_kg - n.weight_kg) > 1e-9, _seconds_apart(r, n), abs(r.weight_kg - n.weight_kg))

    if n.time:
        same_minute = [r for r in day_rows if r.source == n.source and r.time and free(r)
                       and _has_seconds(n.time) != _has_seconds(r.time)
                       and (r.time == n.time[:5] or r.time[:5] == n.time) and _same_value(r, n, "weight_kg")]
        if same_minute:
            return min(same_minute, key=order)
    candidates = [r for r in day_rows if free(r) and _same_weigh_in(r, n)]
    return min(candidates, key=order) if candidates else None


def _new_time(stored: str | None, new: str | None) -> tuple[str | None, bool]:
    """(the time the merged row takes, or None to keep the stored one; whether it only adds precision or fills an
    empty time). Within one minute the time with seconds wins; otherwise the earlier one."""
    if not new or new == stored:
        return None, False
    if not stored:
        return new, True
    if stored == new[:5] and _has_seconds(new):
        return new, True
    if new == stored[:5] and _has_seconds(stored):
        return None, False
    return (new, False) if time_seconds(new) < time_seconds(stored) else (None, False)


def _merge(stored: BodyRow, n: BodyRow, *, fill_only: bool = False) -> tuple[dict[str, list[Any]],
                                                                               dict[str, list[Any]]]:
    """Each non-empty value of ``n`` replaces the stored one; returns (changes, conflicts) as column -> [old, new].

    A value that is the stored one with fewer decimals (72.4 for 72.43) is not a change: the more precise value
    stays, whatever the order of the readings. ``fill_only`` (a copy of the log): only empty stored values are
    filled; a differing value is left as stored and returned in ``conflicts``.

    The ``source`` alone is not a change: the same weigh-in recorded from the chat (``withings``) and found again in
    the monthly export (``withings-export``) stays ``unchanged``. When a measure changes, the source follows the row
    that brought it; a change of the note or of the time alone keeps it (D-101). ``fill_only`` keeps it always."""
    changes: dict[str, list[Any]] = {}
    conflicts: dict[str, list[Any]] = {}
    t, filling = _new_time(stored.time, n.time)
    if t is not None and (filling or not fill_only):
        changes["time"] = [stored.time, t]
        stored.time = t
    for name in (*MEASURES, "note"):
        new = getattr(n, name)
        old = getattr(stored, name)
        if new is None or new == old or (name in NUMBERS and _same_value(stored, n, name)):
            continue
        if fill_only and old is not None:
            conflicts[name] = [old, new]
            continue
        changes[name] = [old, new]
        setattr(stored, name, new)
    for k, v in n.extra.items():
        old_v = stored.extra.get(k)
        if not v.strip() or old_v == v:
            continue
        if fill_only and (old_v or "").strip():
            conflicts[k] = [old_v, v]
            continue
        changes[k] = [old_v, v]
        stored.extra[k] = v
    if not fill_only and set(changes) - {"note", "time"} and n.source != stored.source:
        changes["source"] = [stored.source, n.source]
        stored.source = n.source
    return changes, conflicts


def _index(log: BodyLog) -> dict[dt.date, list[BodyRow]]:
    by_day: dict[dt.date, list[BodyRow]] = {}
    for r in log.rows:
        by_day.setdefault(r.date, []).append(r)
    return by_day


def _merge_one(log: BodyLog, index: dict[dt.date, list[BodyRow]], n: BodyRow, fill_only: bool,
               claimed: dict[int, str | None] | None = None) -> RowResult:
    for k in n.extra:
        if k not in log.extra_columns:
            log.extra_columns.append(k)
    day_rows = index.setdefault(n.date, [])
    match = _find(day_rows, n, claimed)
    if match is not None and claimed is not None and match.key != n.key:
        claimed[id(match)] = n.time
    if match is None:
        row = replace(n, extra=dict(n.extra), decimals={})
        log.rows.append(row)
        day_rows.append(row)
        return RowResult("added", row)
    changes, conflicts = _merge(match, n, fill_only=fill_only)
    return RowResult("updated" if changes else "unchanged", match, changes, conflicts)


def merge_into(log: BodyLog, n: BodyRow, *, fill_only: bool = False) -> RowResult:
    """Add one weigh-in to ``log`` in memory ("Merge"): same key, else the same weigh-in under another key, else new.
    ``add_rows`` indexes the log once for a whole batch instead."""
    res = _merge_one(log, _index(log), n, fill_only)
    log.rows.sort(key=_sort_key)
    return res


# -- writing ------------------------------------------------------------------------------------------------------
def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        # On Windows the replace fails while anything else has the file open for a moment (a reader in another
        # process, an antivirus scan, the sync client of the shared folder). Retried with exponential backoff
        # (REPLACE_ATTEMPTS, about 2 s in total); the last error is raised.
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_WAIT_S * 2 ** attempt)
    finally:
        tmp.unlink(missing_ok=True)


def _backup_key(name: str) -> tuple[dt.datetime, int] | None:
    """(UTC instant, number) of a backup name. New names carry a ``Z`` and are UTC; older names are this machine's
    local time, converted with its current time-zone rules."""
    m = _BACKUP_RE.match(name)
    if m is None:
        return None
    try:
        stamp = dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
        instant = stamp.replace(tzinfo=dt.UTC) if m.group(2) else stamp.astimezone(dt.UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return instant, int(m.group(3) or 1)


def list_backups(paths: Paths) -> list[Path]:
    """Local backups of the log, oldest first (by the instant in the name, then its number)."""
    try:
        found = [(k, p) for p in paths.backups_dir.iterdir() if p.is_file() and (k := _backup_key(p.name))]
    except OSError:
        return []
    return [p for _, p in sorted(found, key=lambda kp: kp[0])]


def _prune(paths: Paths, now: dt.datetime, keep: int, protect: Iterable[Path] = ()) -> None:
    """Keep the newest ``keep`` copies, the last copy of each of the previous ``DAILY_BACKUP_DAYS`` local calendar
    days that has one, and ``protect``; delete the others."""
    backups = list_backups(paths)
    keepers = set(backups[-keep:]) | set(protect)
    today = now.astimezone().date()
    first = today - dt.timedelta(days=DAILY_BACKUP_DAYS)
    last_of_day: dict[dt.date, Path] = {}
    for p in backups:  # oldest first: the last one of a day wins
        k = _backup_key(p.name)
        if k is not None and first <= (day := k[0].astimezone().date()) < today:
            last_of_day[day] = p
    keepers |= set(last_of_day.values())
    for p in backups:
        if p not in keepers:
            p.unlink(missing_ok=True)


def _backup(paths: Paths, src: Path, now: dt.datetime, keep: int, protect: Iterable[Path] = ()) -> Path | None:
    if keep <= 0:
        return None
    paths.backups_dir.mkdir(parents=True, exist_ok=True)
    existing = [k for p in list_backups(paths) if (k := _backup_key(p.name))]
    instant = now.astimezone(dt.UTC).replace(microsecond=0)
    # Never named before the newest copy (the clock went back, or an old local-time name reads later): the copy
    # just made must always sort as the newest.
    if existing and existing[-1][0] > instant:
        instant = existing[-1][0]
    stamp = instant.strftime("%Y%m%d-%H%M%SZ")
    # Several writes in the same second: number after the highest one, never into a name the rotation freed.
    used = [n for t, n in existing if t == instant]
    n = max(used) + 1 if used else 1
    dst = paths.backups_dir / (f"{BACKUP_PREFIX}{stamp}.csv" if n == 1 else f"{BACKUP_PREFIX}{stamp}-{n}.csv")
    shutil.copy2(src, dst)
    _prune(paths, now, keep, [dst, *protect])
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


def _newest_if_same(paths: Paths, path: Path) -> Path | None:
    """The newest backup when it holds exactly the log's bytes."""
    backups = list_backups(paths)
    try:
        return backups[-1] if backups and backups[-1].read_bytes() == path.read_bytes() else None
    except OSError:
        return None


def _write_with_backups(paths: Paths, path: Path, text: str, now: dt.datetime,
                        keep_backups: int) -> tuple[Path | None, Path | None]:
    """Write the log; the newest local backup is always a copy of what the log holds after the write, so a deleted
    or damaged log can be restored to its last state. The version being replaced is backed up first too, unless it
    is already the newest backup (it changed outside garmin-coach: a hand edit, the other machine). Returns (the
    copy of the version replaced, which undoes the write; the copy of the version written)."""
    undo: Path | None = None
    try:
        if path.exists() and keep_backups > 0:
            undo = _newest_if_same(paths, path) or _backup(paths, path, now, keep_backups)
    except OSError as exc:  # the copy of what is being replaced is the safety net: no write without it
        raise BodyLogError(f"cannot save a backup in {paths.backups_dir} ({type(exc).__name__}): nothing was "
                           "written") from None
    try:
        _write_atomic(path, text)
    except OSError as exc:  # tmp + replace: the old file is still there, whole
        raise BodyLogError(f"cannot write {path} ({type(exc).__name__}): nothing was written") from None
    try:
        # the copy of the replaced version survives this rotation even with `body.backups: 1`
        return undo, _backup(paths, path, now, keep_backups, [undo] if undo else [])
    except OSError:
        return undo, None  # the log is written; the caller says the backup is missing, the next write saves one


def _save(paths: Paths, path: Path, log: BodyLog, now: dt.datetime,
          keep_backups: int) -> tuple[Path | None, Path | None]:
    return _write_with_backups(paths, path, dump(log), now, keep_backups)


def add_rows(paths: Paths, rows: Sequence[BodyRow] | Iterable[BodyRow], now: dt.datetime, *,
             keep_backups: int = 20, dry_run: bool = False, only_missing_days: bool = False,
             fill_only: bool = False) -> AddResult:
    """Merge ``rows`` (already validated with ``make_row``) into the log under a lock; rewrite the file only when
    something changed (or the file must be re-encoded as UTF-8), after a local backup. ``dry_run`` computes the same
    result and writes nothing. Raises ``ProfileUnavailable`` (linked folder not reachable) and ``BodyLogError``
    (unreadable file, lock busy, a failed write or backup).

    ``only_missing_days`` (the import from the Garmin cache): a row whose day already has a weigh-in in the log, as
    read under the lock, is left out and reported as unchanged. ``from_garmin`` picks the days before the lock is
    taken; checking again here keeps a weigh-in written meanwhile by another process from getting a duplicate.

    ``fill_only`` (the import of a copy of the log): new weigh-ins are added and empty values filled, a value that
    differs from the stored one is not applied and is returned in the row's ``conflicts``."""
    rows = list(rows)
    today = now.astimezone().date()
    with _locked(paths) as path:
        log = _load_for_write(paths, today)
        index = _index(log)
        present = set(index) if only_missing_days else set()
        claimed: dict[int, str | None] = {}  # stored rows matched by a row of this batch (not by rule 1)
        results = [RowResult("unchanged", r) if r.date in present else _merge_one(log, index, r, fill_only, claimed)
                   for r in rows]
        log.rows.sort(key=_sort_key)
        recode = log.encoding != "utf-8"
        if dry_run or not (recode or any(r.status != "unchanged" for r in results)):
            return AddResult(results, written=False, last=log.last())
        undo, backup = _save(paths, path, log, now, keep_backups)
        return AddResult(results, written=True, backup=backup, last=log.last(), undo=undo, recoded=recode)


def remove_row(paths: Paths, day: dt.date, time: str | None, now: dt.datetime, *, keep_backups: int = 20,
               all_: bool = False) -> RemoveResult:
    """Remove weigh-ins (after a local backup). With ``time`` (``HH:MM`` also finds a row stored with seconds in
    that minute): the row at that time. Without: the day's weigh-in without a time, else the day's only weigh-in.
    Several candidates are an error that lists them, unless ``all_`` removes every one (without ``time``: every
    weigh-in of the day); rows sharing the same date and time (a hand edit) can only be removed that way."""
    t = parse_time(time)
    with _locked(paths) as path:
        log = _load_for_write(paths, now.astimezone().date())
        same_day = [r for r in log.rows if r.date == day]
        if t is not None:
            match = [r for r in same_day if r.time == t]
            if not match and not _has_seconds(t):
                match = [r for r in same_day if r.time and r.time[:5] == t]
        else:
            match = same_day if all_ else ([r for r in same_day if not r.time] or same_day)
        if not match:
            raise BodyLogError(f"no weigh-in on {day.isoformat()}" + (f" at {t}" if t else ""))
        if len(match) > 1 and not all_:
            if len({r.key for r in match}) == 1:
                at = f" at {match[0].time}" if match[0].time else " without a time"
                kgs = ", ".join(f"{cell(r, 'weight_kg')} kg" for r in match)
                raise BodyLogError(f"{len(match)} weigh-ins on {day.isoformat()}{at} have the same date and time "
                                   f"({kgs}): pass --all to remove all of them, or edit the file")
            times = ", ".join(r.time or "no time" for r in match)
            raise BodyLogError(f"{len(match)} weigh-ins on {day.isoformat()} ({times}): give the time, or pass "
                               "--all to remove all of them")
        gone = {id(r) for r in match}
        log.rows = [r for r in log.rows if id(r) not in gone]
        undo, _ = _save(paths, path, log, now, keep_backups)
        return RemoveResult(match, undo)


def _read_text(p: Path) -> str | None:
    try:
        return decode(p.read_bytes())[0]
    except (OSError, UnicodeDecodeError):
        return None


def restore(paths: Paths, name: str | None, now: dt.datetime, *, keep_backups: int = 20) -> Restored:
    """Put a local backup back in place of the log. ``name``: that copy. Without: the newest copy that differs from
    the current log, so after any write by garmin-coach (whose newest copy is the log itself) it is the state before
    that write; when every copy equals the log there is nothing to restore (``BodyLogError``). The current file, if
    any, is kept as a backup too, so a restore can itself be undone (a second ``restore`` puts it back)."""
    with _locked(paths) as path:
        backups = list_backups(paths)
        if not backups:
            raise BodyLogError(f"there is no backup of {BODY_LOG_FILE} on this machine ({paths.backups_dir})")
        current = _read_text(path) if path.exists() else None
        before_last = False
        if name is not None:
            wanted = [p for p in backups if p.name == Path(name).name]
            if not wanted:
                raise BodyLogError(f"no backup named {Path(str(name)).name}: see `garmin-coach body restore --list`")
            src = wanted[-1]
        else:
            older = [p for p in reversed(backups) if current is None or _read_text(p) != current]
            if not older:
                raise BodyLogError(f"every local copy of {BODY_LOG_FILE} equals the current log: there is no earlier "
                                   "state to restore (see `garmin-coach body restore --list`)")
            src = older[0]
            before_last = src != backups[-1]
        text = _read_text(src)
        if text is None:
            raise BodyLogError(f"{src.name} cannot be read")
        restored = parse_text(text, now.astimezone().date())
        if restored.unreadable:
            raise BodyLogError(f"{src.name} cannot be used ({restored.unreadable})")
        if current == text:
            return Restored(src, restored, already=True)
        undo, _ = _write_with_backups(paths, path, text, now, keep_backups)
        return Restored(src, restored, before_last_write=before_last, undo=undo)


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


# -- imports ("Imports") ----------------------------------------------------------------------------------------
@dataclass
class ImportFile:
    kind: str  # "body-log" | "withings-export" | "garmin"
    rows: list[BodyRow]
    invalid: list[str] = field(default_factory=list)  # "line N not valid (...)", every one of them
    warnings: list[str] = field(default_factory=list)  # imported with a change (a comment cut to 120 characters)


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
_WITHINGS_MASSES = ("weight_kg", "fat_mass_kg", "bone_mass_kg", "muscle_mass_kg", "hydration_kg")
_UNIT = re.compile(r"\(\s*([^)]*?)\s*\)\s*$")


def _withings_columns(header: list[str]) -> dict[str, int] | None:
    """Column -> index for a Withings weight export, or None when the header is not one. A mass column read with a
    unit other than kg raises ``BodyLogError``: pounds or stones are never guessed. Columns not read (an extra
    ``Fat ratio (%)``) are not checked."""
    units = [(m.group(1).lower() if (m := _UNIT.search(h)) else None) for h in header]

    def check(cols: dict[str, int]) -> None:
        other = sorted({u for k, i in cols.items() if k in _WITHINGS_MASSES and (u := units[i]) and u != "kg"})
        if other:
            raise BodyLogError(f"the export uses the unit {other[0]!r}: set kilograms in the Withings app, export "
                               "again")

    names = [_UNIT.sub("", h).strip().lower() for h in header]
    cols = {key: names.index(n) for key, opts in _WITHINGS_NAMES.items() for n in opts if n in names}
    if "date" in cols and "weight_kg" in cols and units[cols["weight_kg"]]:
        check(cols)
        return cols
    if len(header) == len(_WITHINGS_ORDER) and all(units[i] for i in range(1, 6)):
        positional = dict(zip(_WITHINGS_ORDER, range(len(header)), strict=True))  # same layout, another language
        check(positional)
        return positional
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
            note = get(rec, "note")
            values: dict[str, Any] = {
                "date": day, "time": None if clock.strip() in ("", "00:00", "00:00:00") else clock,
                "weight_kg": weight_raw, "fat_mass_kg": get(rec, "fat_mass_kg"),  # as given: its decimals count
                "bone_mass_kg": get(rec, "bone_mass_kg"), "muscle_mass_kg": get(rec, "muscle_mass_kg"),
                "note": note, "source": "withings-export",
            }
            hydration = get(rec, "hydration_kg").replace(",", ".")
            if hydration:
                try:
                    h = float(hydration)
                except ValueError:
                    raise BodyError("hydration", f"must be a number, got {hydration!r}") from None
                if weight:
                    values["water_pct"] = water_pct_from_kg(h, weight)  # Withings gives kg, the log keeps a percentage
            out.rows.append(make_row(values, today, truncate_note=True))
            length = len(" ".join(redact(note).split()))
            if length > MAX_NOTE_CHARS:
                out.warnings.append(f"line {i + 1}: comment of {length} characters cut to {MAX_NOTE_CHARS}")
        except BodyError as exc:
            out.invalid.append(f"line {i + 1} not valid ({exc.field}: {exc.reason})")
    return out


def read_import(path: Path, today: dt.date | None = None) -> ImportFile:
    """Read a file to import: the log's own format (a copy, a conflict copy, a spreadsheet with the log's column
    names) or Withings' weight export. Raises ``BodyLogError`` for anything else. UTF-8, else Windows-1252.

    A copy of the log accepts rows up to tomorrow (it may come from the other machine, a time zone ahead)."""
    try:
        text = decode(path.read_bytes())[0]
    except OSError as exc:
        raise BodyLogError(f"{path} cannot be read ({type(exc).__name__})") from None
    except UnicodeDecodeError:
        raise BodyLogError(f"{path} is not UTF-8 text: save it as CSV UTF-8") from None
    delim = _sniff(text)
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
        log = parse_text(text, None, records=records, start=start)
        if log.unreadable:
            raise BodyLogError(f"{path.name} cannot be used ({log.unreadable})")
        invalid = [f"line {n} not valid ({fld}: {reason})" for n, fld, reason in log.invalid]
        rows = log.rows
        if today is not None:
            limit = today + dt.timedelta(days=FUTURE_TOLERANCE_DAYS)
            invalid += [f"weigh-in of {r.date.isoformat()} not valid (date: must not be after "
                        f"{limit.isoformat()})" for r in rows if r.date > limit]
            rows = [r for r in rows if r.date <= limit]
        return ImportFile("body-log", rows, invalid)
    cols = _withings_columns(header)
    if cols is None:
        raise BodyLogError(f"{path.name} is neither a body log (columns date, weight_kg, ...) nor Withings' weight "
                           f"export (weight.csv); its header is: {','.join(header)[:120]}")
    return _withings_rows(records, start, cols, today)


def _garmin_readings(conn: sqlite3.Connection, today: dt.date | None, tz: dt.tzinfo | None,
                     ) -> Iterator[tuple[int, dt.date, BodyRow | BodyError]]:
    """Every weigh-in of the cache's ``weight`` table, oldest first: (position, day, row or the reason it is not
    valid). Grams become kilograms; Garmin's GMT timestamp becomes local time ``HH:MM:SS`` (``tz``, default this
    machine's), left out when it falls on another day than Garmin's own date (the weigh-in keeps its day, not a
    wrong time)."""
    for n, r in enumerate(conn.execute("SELECT * FROM weight WHERE date IS NOT NULL ORDER BY ts_gmt"), start=1):
        try:
            day = dt.date.fromisoformat(r["date"])
        except ValueError:
            continue
        time = None
        try:
            stamp = dt.datetime.fromisoformat(r["ts_gmt"])
            local = (stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.UTC)).astimezone(tz)
            time = local.strftime("%H:%M:%S") if local.date() == day else None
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
            out.invalid.append(f"Garmin weigh-in {n} of {day.isoformat()} not valid ({res.field}: {res.reason})")
        else:
            out.rows.append(res)
    return out


# -- the single accessor (docs/BODY.md, "Where weight is shown") -----------------------------------------------
SOURCE_LOG, SOURCE_GARMIN, SOURCE_ATHLETE = "body-log", "garmin", "athlete.yaml"


def weigh_ins(conn: sqlite3.Connection, inputs: Inputs, start: dt.date | None = None, end: dt.date | None = None,
              ) -> tuple[list[BodyRow], str | None]:
    """The weigh-ins every consumer reads, one source at a time (D-097): the body log when it has a valid row
    (whatever the range), else Garmin's weigh-ins in the cache, else the weight of ``athlete.yaml`` (one row, given
    whatever the range; its day is ``weight_date``, else ``end``), else nothing. Rows oldest first; Garmin readings
    that break the ranges of "Format" are left out. Reads the local cache only: never a Garmin call.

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
