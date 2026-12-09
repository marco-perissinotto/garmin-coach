"""The body log, phase 7.1b (docs/PLAN-BODY.md §3): imports (own format, Withings' export, the Garmin cache),
remove, restore, the doctor check and the status block. Offline; every file here is synthetic."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeClock
from typer.testing import CliRunner

from garmin_coach import body
from garmin_coach.body import BodyLogError, add_rows, from_garmin, load_body_log, make_row, read_import
from garmin_coach.cli import app_cli
from garmin_coach.doctor import _body_check
from garmin_coach.settings import BODY_LOG_FILE, Paths, Settings
from garmin_coach.status import build_status

runner = CliRunner()
TODAY = date(2026, 10, 28)  # FakeClock's local day

# Same layout as the owner's real export (2026-12-08), invented values: newest first, a weigh-in with composition, one
# with weight only, an old entry at midnight (no time) and a comment.
WITHINGS_IT = ('Data,"Peso (kg)","Massa grassa (kg)","Massa ossea (kg)","Massa muscolare (kg)","Idratazione (kg)",'
               'Commenti\n'
               '"2026-10-21 07:31:24",70.40,12.50,2.90,53.10,41.20,\n'
               '"2026-10-20 18:05:00",71.10,,,,,dopo cena\n'
               '"2025-04-22 00:00:00",72.00,,,,,\n')
WITHINGS_EN = ('Date,"Weight (kg)","Fat mass (kg)","Bone mass (kg)","Muscle mass (kg)","Hydration (kg)",Comments\n'
               '"2026-10-21 07:31:24",70.40,12.50,2.90,53.10,41.20,\n')


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _log(paths: Paths) -> Path:
    return paths.config_dir / BODY_LOG_FILE


def _row(day: str, weight: float, time: str | None = "07:00", **kw: object) -> body.BodyRow:
    return make_row({"date": day, "time": time, "weight_kg": weight, **kw}, TODAY)


# -- 1. Withings' export -----------------------------------------------------------------------------------------------
def test_withings_export_is_mapped(tmp_path: Path) -> None:
    imp = read_import(_write(tmp_path, "weight.csv", WITHINGS_IT), TODAY)
    assert imp.kind == "withings-export" and imp.invalid == []
    rich, plain, old = sorted(imp.rows, key=lambda r: r.key, reverse=True)
    assert rich.as_dict() == {"date": "2026-10-21", "time": "07:31", "weight_kg": 70.4, "fat_mass_kg": 12.5,
                              "muscle_mass_kg": 53.1, "bone_mass_kg": 2.9, "water_pct": 58.5,
                              "source": "withings-export"}  # 41.20 kg of water out of 70.40 kg
    assert (plain.time, plain.note, plain.fat_mass_kg) == ("18:05", "dopo cena", None)
    assert (old.date, old.time) == (date(2025, 4, 22), None)  # midnight = an old entry without a time


def test_english_header_and_unknown_language_by_position(tmp_path: Path) -> None:
    assert read_import(_write(tmp_path, "en.csv", WITHINGS_EN), TODAY).rows[0].water_pct == 58.5
    fr = WITHINGS_EN.replace("Date", "Horodatage").replace("Weight", "Poids").replace("Fat mass", "Masse grasse")
    assert read_import(_write(tmp_path, "fr.csv", fr), TODAY).rows[0].fat_mass_kg == 12.5


@pytest.mark.parametrize(("text", "match"), [
    (WITHINGS_EN.replace("(kg)", "(lb)"), "unit 'lb'"),
    ("giorno,chili\n2026-10-20,70\n", "neither a body log"),
    ("date,weight_kg,date\n", "cannot be used"),
])
def test_unusable_imports_are_refused(tmp_path: Path, text: str, match: str) -> None:
    with pytest.raises(BodyLogError, match=match):
        read_import(_write(tmp_path, "x.csv", text), TODAY)


def test_invalid_rows_are_all_listed(tmp_path: Path) -> None:
    bad = WITHINGS_IT + '"2026-10-19 07:00:00",7.10,,,,,\n"ieri",70,,,,,\n'
    imp = read_import(_write(tmp_path, "weight.csv", bad), TODAY)
    assert len(imp.rows) == 3 and imp.invalid == [
        "riga 5 non valida (weight_kg: 7.1 is outside the accepted range 20-300)",
        "riga 6 non valida (date: must be a date as YYYY-MM-DD, got 'ieri')",
    ]


# -- 2. merging imports ------------------------------------------------------------------------------------------------
def test_reimporting_adds_nothing_and_a_chat_reading_is_not_churned(paths: Paths, clock: FakeClock,
                                                                    tmp_path: Path) -> None:
    add_rows(paths, [_row("2026-10-20", 71.1, "18:05", source="withings")], clock())  # recorded from the chat
    rows = read_import(_write(tmp_path, "weight.csv", WITHINGS_IT), TODAY).rows
    res = add_rows(paths, rows, clock())
    assert res.counts() == {"added": 2, "updated": 1, "unchanged": 0}
    upd = next(r for r in res.results if r.status == "updated")
    # the export's comment completes the row; a note alone leaves the source as it was (D-101)
    assert upd.changes == {"note": [None, "dopo cena"]} and upd.row.source == "withings"

    again = add_rows(paths, rows, clock())
    assert again.counts() == {"added": 0, "updated": 0, "unchanged": 3} and not again.written
    # The source alone is not a change: the same reading from the chat stays as it is.
    res = add_rows(paths, [_row("2026-10-21", 70.4, "07:31", source="withings")], clock())
    assert res.counts()["unchanged"] == 1 and load_body_log(paths).rows[-1].source == "withings-export"


def test_importing_a_conflict_copy_merges_by_union(paths: Paths, clock: FakeClock, tmp_path: Path) -> None:
    add_rows(paths, [_row("2026-10-01", 70.0), _row("2026-10-02", 70.2)], clock())
    copy = tmp_path / "body-log (1).csv"
    copy.write_text(_log(paths).read_text(encoding="utf-8").replace("2026-10-01,07:00,70", "2026-10-03,07:00,69.8"),
                    encoding="utf-8")  # the other machine: 10-02 and 10-03
    imp = read_import(copy, TODAY)
    assert imp.kind == "body-log"
    assert add_rows(paths, imp.rows, clock()).counts() == {"added": 1, "updated": 0, "unchanged": 1}
    assert [r.date.day for r in load_body_log(paths).rows] == [1, 2, 3]


def _garmin_weights(conn: sqlite3.Connection) -> None:
    conn.executemany("INSERT INTO weight (ts_gmt, date, weight_g, bmi, source) VALUES (?, ?, ?, ?, 'weight.all')",
                     [("2026-10-20T06:00:00", "2026-10-20", 70300.0, 22.4),
                      ("2026-10-21T06:31:00", "2026-10-21", 70100.0, 22.36),
                      ("2026-10-22T06:00:00", "2026-10-22", 9000.0, None)])  # 9 kg: a broken reading


def test_from_garmin_fills_only_the_missing_days(paths: Paths, clock: FakeClock, conn: sqlite3.Connection) -> None:
    add_rows(paths, [_row("2026-10-20", 70.4)], clock())
    _garmin_weights(conn)
    rome = timezone(timedelta(hours=2))  # fixed zones: the same result on every machine
    imp = from_garmin(conn, load_body_log(paths), TODAY, tz=rome)
    assert [r.date.day for r in imp.rows] == [21] and len(imp.invalid) == 1
    r = imp.rows[0]
    assert (r.weight_kg, r.bmi, r.time, r.source) == (70.1, 22.4, "08:31", "garmin")
    # West of Greenwich 06:31 GMT is still the evening before: the weigh-in keeps Garmin's day and loses the time.
    pacific = timezone(timedelta(hours=-8))
    assert from_garmin(conn, load_body_log(paths), TODAY, tz=pacific).rows[0].time is None


def test_from_garmin_does_not_duplicate_a_day_written_meanwhile(paths: Paths, clock: FakeClock,
                                                                 conn: sqlite3.Connection) -> None:
    _garmin_weights(conn)
    imp = from_garmin(conn, load_body_log(paths), TODAY, tz=UTC)  # 10-20 and 10-21 are missing
    add_rows(paths, [_row("2026-10-21", 70.1, "07:00")], clock())  # another process, before the import's lock
    res = add_rows(paths, imp.rows, clock(), only_missing_days=True)
    assert res.counts() == {"added": 1, "updated": 0, "unchanged": 1}
    assert [(r.key, r.source) for r in load_body_log(paths).rows] == [
        (("2026-10-20", "06:00"), "garmin"), (("2026-10-21", "07:00"), "manual")]


def test_an_unreadable_log_is_never_overwritten_by_an_import(paths: Paths, clock: FakeClock,
                                                             conn: sqlite3.Connection) -> None:
    _log(paths).parent.mkdir(parents=True, exist_ok=True)
    _log(paths).write_text("giorno;chili\n2026-10-20;70\n", encoding="utf-8")  # a header garmin-coach cannot use
    _garmin_weights(conn)
    imp = from_garmin(conn, load_body_log(paths), TODAY)
    with pytest.raises(BodyLogError, match="cannot be read"):
        add_rows(paths, imp.rows, clock(), only_missing_days=True)
    assert _log(paths).read_text(encoding="utf-8") == "giorno;chili\n2026-10-20;70\n"


def test_a_failed_backup_is_reported(paths: Paths, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    add_rows(paths, [_row("2026-10-01", 70.0)], clock())
    before = _log(paths).read_bytes()
    _log(paths).write_text(_log(paths).read_text(encoding="utf-8") + "2026-10-02,,70.2,,,,,,,,,,manual,\n",
                           encoding="utf-8")  # edited by hand: the next write must back it up first
    edited = _log(paths).read_bytes()
    real = body._backup

    def full_disk(*args: object, **kw: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(body, "_backup", full_disk)
    with pytest.raises(BodyLogError, match="cannot save a backup .*nothing was written"):
        add_rows(paths, [_row("2026-10-03", 69.9)], clock())
    assert _log(paths).read_bytes() == edited != before

    calls = []

    def fail_after_the_write(*args: Any, **kw: Any) -> Path | None:
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(*args, **kw)

    monkeypatch.setattr(body, "_backup", fail_after_the_write)
    res = add_rows(paths, [_row("2026-10-03", 69.9)], clock())
    assert res.written and res.backup is None and len(load_body_log(paths).rows) == 3


# -- 3. remove and restore ---------------------------------------------------------------------------------------------
def test_remove(paths: Paths, clock: FakeClock) -> None:
    add_rows(paths, [_row("2026-10-20", 70.4, "07:00"), _row("2026-10-20", 71.0, "19:00"),
                     _row("2026-10-21", 70.2, None)], clock())
    with pytest.raises(BodyLogError, match=r"2 weigh-ins on 2026-10-20 \(07:00, 19:00\): give the time"):
        body.remove_row(paths, date(2026, 10, 20), None, clock())
    assert body.remove_row(paths, date(2026, 10, 20), "19:00", clock()).weight_kg == 71.0
    assert body.remove_row(paths, date(2026, 10, 21), None, clock()).weight_kg == 70.2
    assert body.remove_row(paths, date(2026, 10, 20), None, clock()).time == "07:00"  # now the only one
    with pytest.raises(BodyLogError, match="no weigh-in on 2026-10-20"):
        body.remove_row(paths, date(2026, 10, 20), None, clock())
    assert load_body_log(paths).rows == [] and len(body.list_backups(paths)) == 4  # the add, then each removal


def test_restore_after_the_file_was_lost(paths: Paths, clock: FakeClock) -> None:
    with pytest.raises(BodyLogError, match="no backup"):
        body.restore(paths, None, clock())
    for day, kg in (("2026-10-01", 70.0), ("2026-10-02", 70.2), ("2026-10-03", 69.9)):
        add_rows(paths, [_row(day, kg)], clock())
        clock.advance(seconds=1)
    full = _log(paths).read_bytes()
    first, _, third = body.list_backups(paths)  # one, two and three rows

    _log(paths).unlink()
    src, restored = body.restore(paths, None, clock())  # a single import, then the file is lost: all of it is back
    assert src == third and len(restored.rows) == 3 and _log(paths).read_bytes() == full

    clock.advance(seconds=1)
    body.restore(paths, first.name, clock())
    assert len(load_body_log(paths).rows) == 1
    assert body.list_backups(paths)[-1].read_bytes() == _log(paths).read_bytes()  # the newest copy = the log
    assert full in [p.read_bytes() for p in body.list_backups(paths)]  # what the restore replaced is still there
    with pytest.raises(BodyLogError, match="no backup named nope.csv"):
        body.restore(paths, "nope.csv", clock())


# -- 4. doctor and status ----------------------------------------------------------------------------------------------
def test_doctor_and_status(paths: Paths, settings: Settings, clock: FakeClock, conn: sqlite3.Connection) -> None:
    c = _body_check(paths, TODAY)
    assert c.ok and not c.critical and c.detail.startswith("none yet")
    assert build_status(conn, settings, clock, paths=paths)["body_log"] == {"file": BODY_LOG_FILE, "exists": False,
                                                                            "rows": 0}
    add_rows(paths, [_row("2026-10-01", 70.0), _row("2026-10-25", 69.5, "06:50")], clock())
    c = _body_check(paths, TODAY)
    assert c.ok and "2 weigh-ins, 2026-10-01 .. 2026-10-25, last 3 days ago" in c.detail
    assert build_status(conn, settings, clock, paths=paths)["body_log"] == {
        "file": BODY_LOG_FILE, "exists": True, "rows": 2, "first": "2026-10-01", "days_since_last": 3,
        "last": {"date": "2026-10-25", "time": "06:50", "weight_kg": 69.5, "source": "manual"}}

    with _log(paths).open("a", encoding="utf-8") as fh:
        fh.write("2026-10-26,,999,,,,,,,,,,manual,\n")
    c = _body_check(paths, TODAY)
    assert not c.ok and not c.critical and "riga 4 non valida" in c.detail
    assert len(build_status(conn, settings, clock, paths=paths)["body_log"]["problems"]) == 1


# -- 5. CLI ------------------------------------------------------------------------------------------------------------
def test_cli_import_dry_run_then_real_then_again(paths: Paths, tmp_path: Path) -> None:
    f = _write(tmp_path, "weight.csv", WITHINGS_IT)
    out = runner.invoke(app_cli, ["body", "import", str(f), "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "3 weigh-ins read; added 3, updated 0, unchanged 0" in out.output and "dry run" in out.output
    assert not _log(paths).exists()
    out = runner.invoke(app_cli, ["body", "import", str(f)])
    assert out.exit_code == 0 and "added 3" in out.output and "written:" in out.output
    out = runner.invoke(app_cli, ["body", "import", str(f)])
    assert "added 0, updated 0, unchanged 3" in out.output and "nothing to write" in out.output
    rows = json.loads(runner.invoke(app_cli, ["body", "show", "--days", "0", "--json"]).output)["rows"]
    assert [r["date"] for r in rows] == ["2025-04-22", "2026-10-20", "2026-10-21"]


def test_cli_import_is_all_or_nothing(paths: Paths, tmp_path: Path) -> None:
    f = _write(tmp_path, "weight.csv", WITHINGS_IT + '"2026-10-19 07:00:00",7.10,,,,,\n')
    out = runner.invoke(app_cli, ["body", "import", str(f)])
    assert out.exit_code == 1 and "riga 5 non valida" in out.output and "nothing was written" in out.output
    assert not _log(paths).exists()
    out = runner.invoke(app_cli, ["body", "import", str(f), "--skip-invalid"])
    assert out.exit_code == 0 and "added 3" in out.output and "invalid 1 (skipped)" in out.output
    assert runner.invoke(app_cli, ["body", "import"]).exit_code == 2  # neither a file nor --from-garmin


def test_cli_import_from_garmin(paths: Paths, conn: sqlite3.Connection) -> None:
    _garmin_weights(conn)
    conn.commit()
    _log(paths).write_text("giorno;chili\n2026-10-20;70\n", encoding="utf-8")
    out = runner.invoke(app_cli, ["body", "import", "--from-garmin", "--skip-invalid"])
    assert out.exit_code == 1 and "cannot be read" in out.output and "nothing was written" in out.output
    assert _log(paths).read_text(encoding="utf-8") == "giorno;chili\n2026-10-20;70\n"  # never overwritten

    _log(paths).unlink()
    out = runner.invoke(app_cli, ["body", "import", "--from-garmin", "--skip-invalid"])
    assert out.exit_code == 0, out.output
    assert "Garmin cache (garmin): 2 weigh-ins read; added 2" in out.output and "invalid 1 (skipped)" in out.output
    out = runner.invoke(app_cli, ["body", "import", "--from-garmin", "--skip-invalid"])
    assert "0 weigh-ins read" in out.output and "nothing to write" in out.output


def test_cli_remove_and_restore(paths: Paths) -> None:
    day = (date.today() - timedelta(days=1)).isoformat()
    runner.invoke(app_cli, ["body", "add", day, "70.4", "--time", "07:00"])
    runner.invoke(app_cli, ["body", "add", day, "71.0", "--time", "19:00"])
    out = runner.invoke(app_cli, ["body", "remove", day])
    assert out.exit_code == 1 and "give the time" in out.output
    out = runner.invoke(app_cli, ["body", "remove", day, "19:00"])
    assert out.exit_code == 0 and out.output.strip() == f"removed: {day} 19:00 71 kg (manual)"
    _log(paths).unlink()
    listed = runner.invoke(app_cli, ["body", "restore", "--list"]).output.splitlines()
    assert len(listed) == 3 and listed[0].endswith("1 weigh-ins, last " + day)  # newest first: after the removal
    out = runner.invoke(app_cli, ["body", "restore"])
    assert out.exit_code == 0 and "restored body-log.bak-" in out.output and "1 weigh-ins" in out.output
    assert [r.time for r in load_body_log(paths).rows] == ["07:00"]  # the log as it was before it was deleted
