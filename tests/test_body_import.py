"""The body log, phase 7.1b (docs/BODY.md "Imports"): imports (own format, Withings' export, the Garmin cache),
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
    assert rich.as_dict() == {"date": "2026-10-21", "time": "07:31:24", "weight_kg": 70.4, "fat_mass_kg": 12.5,
                              "muscle_mass_kg": 53.1, "bone_mass_kg": 2.9, "water_pct": 58.5,
                              "source": "withings-export"}  # 41.20 kg of water out of 70.40 kg
    assert (plain.time, plain.note, plain.fat_mass_kg) == ("18:05:00", "dopo cena", None)  # seconds as given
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
        "line 5 not valid (weight_kg: 7.1 is outside the accepted range 20-300)",
        "line 6 not valid (date: must be a date as YYYY-MM-DD, got 'ieri')",
    ]


# -- 2. merging imports ------------------------------------------------------------------------------------------------
def test_reimporting_adds_nothing_and_a_chat_reading_is_not_churned(paths: Paths, clock: FakeClock,
                                                                    tmp_path: Path) -> None:
    add_rows(paths, [_row("2026-10-20", 71.1, "18:05", source="withings")], clock())  # recorded from the chat
    rows = read_import(_write(tmp_path, "weight.csv", WITHINGS_IT), TODAY).rows
    res = add_rows(paths, rows, clock())
    assert res.counts() == {"added": 2, "updated": 1, "unchanged": 0}
    upd = next(r for r in res.results if r.status == "updated")
    # the export's comment completes the row and its time gains the seconds; a note or a time alone leaves the source
    # as it was (D-101)
    assert upd.changes == {"time": ["18:05", "18:05:00"], "note": [None, "dopo cena"]}
    assert upd.row.source == "withings"

    again = add_rows(paths, rows, clock())
    assert again.counts() == {"added": 0, "updated": 0, "unchanged": 3} and not again.written
    # The source alone is not a change: the same reading from the chat stays as it is.
    res = add_rows(paths, [_row("2026-10-21", 70.4, "07:31", source="withings")], clock())
    assert res.counts()["unchanged"] == 1 and load_body_log(paths).rows[-1].source == "withings-export"


def test_water_kg_is_converted_like_the_exports_hydration(paths: Paths, clock: FakeClock, tmp_path: Path) -> None:
    row = make_row({"date": "2026-10-20", "weight_kg": 68.82, "water_kg": 40.76}, TODAY)
    assert row.water_pct == 59.2 and not hasattr(row, "water_kg") and "water_kg" not in row.as_dict()
    assert make_row({"date": "2026-10-20", "weight_kg": 68.82, "water_kg": "40,76"}, TODAY).water_pct == 59.2
    # the same weigh-in typed from the chat and found again in the export: nothing to merge
    chat = make_row({"date": "2026-10-21", "time": "07:31:24", "weight_kg": 70.4, "fat_mass_kg": 12.5,
                     "bone_mass_kg": 2.9, "muscle_mass_kg": 53.1, "water_kg": 41.2, "source": "withings"}, TODAY)
    add_rows(paths, [chat], clock())
    exported = next(r for r in read_import(_write(tmp_path, "weight.csv", WITHINGS_IT), TODAY).rows
                    if r.date == date(2026, 10, 21))
    res = add_rows(paths, [exported], clock())
    assert res.counts() == {"added": 0, "updated": 0, "unchanged": 1} and not res.written and not res.results[0].conflicts
    assert load_body_log(paths).rows[0].water_pct == 58.5


def test_water_kg_is_never_stored_and_body_add_takes_it(paths: Paths, clock: FakeClock) -> None:
    res = runner.invoke(app_cli, ["body", "add", "2026-10-20", "68.82", "--water-kg", "40.76"])
    assert res.exit_code == 0, res.output
    header, line = _log(paths).read_text(encoding="utf-8").splitlines()[:2]
    assert header == ",".join(body.COLUMNS) and "water_kg" not in header
    assert dict(zip(header.split(","), line.split(","), strict=False))["water_pct"] == "59.2"
    bad = runner.invoke(app_cli, ["body", "add", "2026-10-21", "70", "--water-kg", "5"])
    assert bad.exit_code == 1 and "water_kg" in bad.output


@pytest.mark.parametrize(("extra", "match"), [
    ({"water_kg": 0}, "water_kg: 0 must be more than 0 and less than the weight"),
    ({"water_kg": -3}, "water_kg: -3 must be more than 0"),
    ({"water_kg": 70.0}, "water_kg: 70 must be more than 0 and less than the weight (70 kg)"),
    ({"water_kg": 80}, "water_kg: 80 must be more than 0"),
    ({"water_kg": "molta"}, "water_kg: must be a number, got 'molta'"),
    ({"water_kg": float("nan")}, "water_kg: nan must be more than 0"),
    ({"water_kg": 5}, "water_kg: 5 kg of 70 kg is 7.1 %, outside the accepted water range 20-85 %"),
    ({"water_kg": 65}, "water_kg: 65 kg of 70 kg is 92.9 %, outside the accepted water range 20-85 %"),
    ({"water_kg": 40, "water_pct": 57.1}, "water_kg: and water_pct are the same measure: send only one"),
    ({"lean_mass_kg": 55}, "lean_mass_kg: is derived from the fat mass and must not be sent"),
    ({"fat_free_mass": 55}, "fat_free_mass: is derived from the fat mass and must not be sent"),
])
def test_water_kg_and_lean_mass_are_refused(extra: dict[str, Any], match: str) -> None:
    with pytest.raises(body.BodyError) as exc:
        make_row({"date": "2026-10-20", "weight_kg": 70.0, **extra}, TODAY)
    assert str(exc.value).startswith(match)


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
    assert (r.weight_kg, r.bmi, r.time, r.source) == (70.1, 22.4, "08:31:00", "garmin")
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
        (("2026-10-20", "06:00:00"), "garmin"), (("2026-10-21", "07:00"), "manual")]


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
    assert body.remove_row(paths, date(2026, 10, 20), "19:00", clock()).rows[0].weight_kg == 71.0
    assert body.remove_row(paths, date(2026, 10, 21), None, clock()).rows[0].weight_kg == 70.2
    assert body.remove_row(paths, date(2026, 10, 20), None, clock()).rows[0].time == "07:00"  # now the only one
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
    res = body.restore(paths, None, clock())  # a single import, then the file is lost: all of it is back
    assert res.src == third and len(res.log.rows) == 3 and _log(paths).read_bytes() == full
    assert not res.before_last_write and res.undo is None  # there was no file to keep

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
    assert out.exit_code == 1 and "line 5 not valid" in out.output and "nothing was written" in out.output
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
    assert "0 weigh-ins read" in out.output and "nothing to import" in out.output


def test_cli_remove_and_restore(paths: Paths) -> None:
    day = (date.today() - timedelta(days=1)).isoformat()
    runner.invoke(app_cli, ["body", "add", day, "70.4", "--time", "07:00"])
    runner.invoke(app_cli, ["body", "add", day, "71.0", "--time", "19:00"])
    out = runner.invoke(app_cli, ["body", "remove", day])
    assert out.exit_code == 1 and "give the time" in out.output
    out = runner.invoke(app_cli, ["body", "remove", day, "19:00"])
    removed, undo = out.output.strip().splitlines()
    assert out.exit_code == 0 and removed == f"removed: {day} 19:00 71 kg (manual)"
    assert undo.startswith("undo with: garmin-coach body restore body-log.bak-")
    _log(paths).unlink()
    listed = runner.invoke(app_cli, ["body", "restore", "--list"]).output.splitlines()
    assert len(listed) == 3 and listed[0].endswith("1 weigh-ins, last " + day)  # newest first: after the removal
    out = runner.invoke(app_cli, ["body", "restore"])
    assert out.exit_code == 0 and "restored body-log.bak-" in out.output and "1 weigh-ins" in out.output
    assert [r.time for r in load_body_log(paths).rows] == ["07:00"]  # the log as it was before it was deleted


# -- 6. review of 2026-12-09 -------------------------------------------------------------------------------------------
def test_restore_without_a_name_undoes_the_last_write(paths: Paths, clock: FakeClock) -> None:
    with pytest.raises(BodyLogError, match="no backup"):
        body.restore(paths, None, clock())
    add_rows(paths, [_row("2026-10-01", 70.0)], clock())
    with pytest.raises(BodyLogError, match="equals the current log: there is no earlier state"):
        body.restore(paths, None, clock())  # the only copy is the log itself
    one = _log(paths).read_bytes()
    clock.advance(seconds=1)
    add_rows(paths, [_row("2026-10-02", 70.2)], clock())
    two = _log(paths).read_bytes()
    clock.advance(seconds=1)
    res = body.restore(paths, None, clock())
    assert res.before_last_write and not res.already and len(res.log.rows) == 1 and _log(paths).read_bytes() == one
    assert res.undo is not None and res.undo.read_bytes() == two
    assert body.list_backups(paths)[-1].read_bytes() == one  # the newest copy is the log again
    clock.advance(seconds=1)
    assert len(body.restore(paths, None, clock()).log.rows) == 2 and _log(paths).read_bytes() == two  # undone
    res = body.restore(paths, body.list_backups(paths)[-1].name, clock())
    assert res.already  # a named copy already in place: nothing written


def test_cli_restore_names_the_copy_and_refuses_a_no_op(paths: Paths) -> None:
    day = (date.today() - timedelta(days=1)).isoformat()
    runner.invoke(app_cli, ["body", "add", day, "70.4", "--time", "07:00"])
    out = runner.invoke(app_cli, ["body", "restore"])
    assert out.exit_code == 1 and "no earlier state" in out.output
    out = runner.invoke(app_cli, ["body", "add", day, "71.0", "--time", "19:00"])
    out = runner.invoke(app_cli, ["body", "restore"])
    assert out.exit_code == 0, out.output
    assert ", the state before the last write: 1 weigh-ins in" in out.output and "undo with: garmin-coach" in out.output
    assert [r.time for r in load_body_log(paths).rows] == ["07:00"]


def test_backup_names_are_utc_and_sort_with_the_old_local_names(paths: Paths, clock: FakeClock) -> None:
    paths.backups_dir.mkdir(parents=True, exist_ok=True)
    old = paths.backups_dir / f"body-log.bak-{(clock() - timedelta(hours=1)).astimezone():%Y%m%d-%H%M%S}.csv"
    old.write_text("date,weight_kg\n", encoding="utf-8")  # written before this change: local time, no Z
    res = add_rows(paths, [_row("2026-10-01", 70.0)], clock())
    assert res.backup is not None and res.backup.name == f"body-log.bak-{clock().astimezone(UTC):%Y%m%d-%H%M%S}Z.csv"
    assert body.list_backups(paths) == [old, res.backup]
    # an old name that reads later than now (written in a zone ahead, or the clock went back): the copy just made
    # is still the newest, so the newest copy always equals the log
    ahead = paths.backups_dir / f"body-log.bak-{(clock() + timedelta(hours=3)).astimezone():%Y%m%d-%H%M%S}.csv"
    ahead.write_text("date,weight_kg\n", encoding="utf-8")
    res = add_rows(paths, [_row("2026-10-02", 70.2)], clock())
    assert res.backup is not None
    assert body.list_backups(paths)[-1] == res.backup and res.backup.read_bytes() == _log(paths).read_bytes()


def test_backups_keep_the_last_copy_of_each_of_the_last_30_days(paths: Paths, clock: FakeClock) -> None:
    start = date(2026, 8, 1)
    for d in range(40):
        for kg in (70.0, 70.1):  # two writes a day
            add_rows(paths, [_row((start + timedelta(days=d)).isoformat(), kg)], clock(), keep_backups=2)
            clock.advance(minutes=1)
        clock.advance(days=1)
    clock.advance(days=-1)
    days = [k[0].astimezone().date() for p in body.list_backups(paths) if (k := body._backup_key(p.name))]
    today = clock().astimezone().date()
    assert len(days) == 32 and days[-2:] == [today, today]  # the newest two ...
    assert days[:-2] == [today - timedelta(days=i) for i in range(30, 0, -1)]  # ... and one a day for 30 days
    oldest = body.parse_text(body.list_backups(paths)[0].read_text("utf-8")).rows
    assert oldest[-1].weight_kg == 70.1  # the last copy of its day


def test_with_one_backup_the_copy_of_a_hand_edit_survives_the_write(paths: Paths, clock: FakeClock) -> None:
    add_rows(paths, [_row("2026-10-01", 70.0)], clock(), keep_backups=1)
    with _log(paths).open("a", encoding="utf-8") as fh:
        fh.write("2026-10-02,,70.2,,,,,,,,,,manual,a mano\n")
    edited = _log(paths).read_bytes()
    res = add_rows(paths, [_row("2026-10-03", 69.9)], clock(), keep_backups=1)
    assert res.undo is not None and res.undo.read_bytes() == edited
    assert body.list_backups(paths) == [res.undo, res.backup]


def test_importing_a_copy_fills_and_never_overwrites(paths: Paths, tmp_path: Path) -> None:
    def show() -> dict[str, dict[str, Any]]:
        out = runner.invoke(app_cli, ["body", "show", "--days", "0", "--json"]).output
        return {r["date"]: r for r in json.loads(out)["rows"]}

    runner.invoke(app_cli, ["body", "add", "2026-10-01", "70.0", "--time", "07:00"])
    runner.invoke(app_cli, ["body", "add", "2026-10-02", "72.4", "--time", "07:00"])  # corrected by hand
    copy = _write(tmp_path, "body-log (1).csv", f"{','.join(body.COLUMNS)}\n"
                  "2026-10-01,07:00,70.0,15.0,,,,,,,,,manual,\n"  # an empty value of the log: filled
                  "2026-10-02,07:00,74.2,,,,,,,,,,manual,\n"  # the value before the correction: kept
                  "2026-10-03,07:00,69.8,,,,,,,,,,manual,\n")  # new, or removed from the log meanwhile
    out = runner.invoke(app_cli, ["body", "import", str(copy), "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "added 1, updated 1, unchanged 1" in out.output
    assert "2026-10-02 07:00: kept weight_kg 72.4, the file says 74.2" in out.output
    assert "1 values of the file differ from the log and were kept" in out.output and "--overwrite" in out.output
    assert "1 weigh-ins added from the copy: if you had removed some of them, remove them again" in out.output
    assert "dry run" in out.output and "2026-10-03" not in show()
    out = runner.invoke(app_cli, ["body", "import", str(copy)])
    assert out.exit_code == 0 and "undo with: garmin-coach body restore body-log.bak-" in out.output
    rows = show()
    assert rows["2026-10-02"]["weight_kg"] == 72.4 and rows["2026-10-01"]["fat_pct"] == 15.0 and "2026-10-03" in rows
    out = runner.invoke(app_cli, ["body", "import", str(copy)])
    assert "nothing to write: the log already has every weigh-in, and its differing values were kept" in out.output
    out = runner.invoke(app_cli, ["body", "import", str(copy), "--overwrite"])
    assert "2026-10-02 07:00: weight_kg 72.4 -> 74.2" in out.output and show()["2026-10-02"]["weight_kg"] == 74.2
    withings = _write(tmp_path, "weight.csv", WITHINGS_IT)
    assert runner.invoke(app_cli, ["body", "import", str(withings), "--overwrite"]).exit_code == 2
    assert runner.invoke(app_cli, ["body", "import", "--from-garmin", "--overwrite"]).exit_code == 2


def test_withings_long_comments_are_cut_and_unread_columns_are_not_checked(paths: Paths, tmp_path: Path) -> None:
    comment = " ".join(["cena"] * 26)  # 129 characters
    text = (WITHINGS_EN.splitlines()[0] + ',"Fat ratio (%)"\n'
            f'"2026-10-21 07:31:24",70.40,12.50,2.90,53.10,41.20,{comment},17.8\n')
    f = _write(tmp_path, "weight.csv", text)
    imp = read_import(f, TODAY)
    assert imp.invalid == [] and imp.warnings == ["line 2: comment of 129 characters cut to 120"]
    note = imp.rows[0].note or ""
    assert len(note) == 120 and note.endswith("…") and imp.rows[0].weight_kg == 70.4
    out = runner.invoke(app_cli, ["body", "import", str(f)])
    assert out.exit_code == 0 and "comment of 129 characters cut to 120" in out.output and "added 1" in out.output
    with pytest.raises(BodyLogError, match="unit 'lb'"):  # a mass column read in pounds is still refused
        read_import(_write(tmp_path, "lb.csv", text.replace("Weight (kg)", "Weight (lb)")), TODAY)


def test_remove_by_minute_and_rows_with_the_same_key(paths: Paths, clock: FakeClock) -> None:
    add_rows(paths, [_row("2026-10-20", 70.4, "07:00:10", source="withings-export"),
                     _row("2026-10-20", 70.5, "07:00:50", source="withings-export"),
                     _row("2026-10-21", 70.2, "07:12:34", source="withings-export")], clock())
    assert body.remove_row(paths, date(2026, 10, 21), "07:12", clock()).rows[0].time == "07:12:34"
    with pytest.raises(BodyLogError, match=r"2 weigh-ins on 2026-10-20 \(07:00:10, 07:00:50\): give the time"):
        body.remove_row(paths, date(2026, 10, 20), "07:00", clock())
    assert body.remove_row(paths, date(2026, 10, 20), "07:00:50", clock()).rows[0].weight_kg == 70.5

    _log(paths).write_text(f"{','.join(body.COLUMNS)}\n2026-10-22,07:00,70.1,,,,,,,,,,manual,\n"
                           "2026-10-22,07:00,70.1,,,,,,,,,,manual,\n", encoding="utf-8")  # a hand edit
    out = runner.invoke(app_cli, ["body", "remove", "2026-10-22", "07:00"])
    assert out.exit_code == 1 and "have the same date and time (70.1 kg, 70.1 kg): pass --all" in out.output
    out = runner.invoke(app_cli, ["body", "remove", "2026-10-22", "07:00", "--all"])
    assert out.exit_code == 0 and out.output.count("removed: 2026-10-22 07:00 70.1 kg") == 2
    assert load_body_log(paths).rows == []


def test_cli_messages(paths: Paths, tmp_path: Path) -> None:
    out = runner.invoke(app_cli, ["body", "add", "2026-10-20", "700"])
    assert out.exit_code == 1 and "outside the accepted range" in out.output and "[red]" not in out.output
    day = (date.today() - timedelta(days=1)).isoformat()
    runner.invoke(app_cli, ["body", "add", day, "70.4", "--time", "07:00:12"])
    out = runner.invoke(app_cli, ["body", "show"])
    assert "07:00:12" in out.output and "note" not in out.output
    runner.invoke(app_cli, ["body", "add", day, "70.4", "--time", "07:00:12", "--note", "pizza [ieri] sera"])
    lines = runner.invoke(app_cli, ["body", "show"]).output.splitlines()
    assert lines[1].endswith("  note") and lines[2].endswith("  pizza [ieri] sera")
    empty = _write(tmp_path, "empty.csv", ",".join(body.COLUMNS) + "\n")
    out = runner.invoke(app_cli, ["body", "import", str(empty)])
    assert "nothing to import: the file has no valid weigh-in" in out.output and "nothing to write" not in out.output


def test_cli_show_json_with_an_unreachable_folder(paths: Paths, tmp_path: Path) -> None:
    from garmin_coach import profile

    drive = tmp_path / "drive"
    drive.mkdir()
    profile.link(paths, drive / "coach")
    (drive / "coach").rename(drive / "gone")
    for args in (["body", "show"], ["body", "show", "--json"]):
        out = runner.invoke(app_cli, args)
        assert out.exit_code == 1 and "not reachable" in out.output
