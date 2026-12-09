"""The body log (body.py, docs/PLAN-BODY.md phase 7.1a): tolerant reading, validation, merge, atomic write,
backups, the shared profile folder and the CLI. Offline: nothing here contacts Garmin or Withings."""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeClock
from typer.testing import CliRunner

from garmin_coach import body, profile
from garmin_coach.athlete import load_inputs
from garmin_coach.body import BodyError, BodyLogError, add_rows, load_body_log, make_row, parse_text
from garmin_coach.cli import app_cli
from garmin_coach.settings import BODY_LOG_FILE, PROFILE_FILES, Paths, ProfileUnavailable

runner = CliRunner()
HEADER = ",".join(body.COLUMNS)


def _today(clock: FakeClock) -> date:
    return clock().astimezone().date()


def _row(**kw: Any) -> body.BodyRow:
    values = {"date": "2026-10-20", "weight_kg": 70.4, **kw}
    return make_row(values, date(2026, 10, 28))


def _file(paths: Paths) -> Path:
    return paths.config_dir / BODY_LOG_FILE


def _add(paths: Paths, clock: FakeClock, *rows: body.BodyRow) -> body.AddResult:
    return add_rows(paths, rows, clock())


# -- 1. round trip ----------------------------------------------------------------------------------------------------
def test_round_trip_writes_the_documented_format(paths: Paths, clock: FakeClock) -> None:
    res = _add(paths, clock, _row(date="2026-10-21", time="07:12", fat_pct="12,1", muscle_mass_kg=56.94, source="withings",
                                  note="  dopo\nil lungo  "),
               _row(date="2026-10-20", bmr_kcal=1650.4, heart_rate_bpm="58"))
    assert res.written and res.counts() == {"added": 2, "updated": 0, "unchanged": 0}
    text = _file(paths).read_bytes().decode("utf-8")
    assert "\r" not in text and not text.startswith("﻿")
    assert text.splitlines() == [
        HEADER,
        "2026-10-20,,70.4,,,,,,,,1650,58,manual,",
        "2026-10-21,07:12,70.4,12.1,,56.94,,,,,,,withings,dopo il lungo",
    ]
    log = load_body_log(paths, _today(clock))
    assert log.problems == [] and [r.key for r in log.rows] == [("2026-10-20", ""), ("2026-10-21", "07:12")]
    assert log.rows[1].as_dict() == {"date": "2026-10-21", "time": "07:12", "weight_kg": 70.4, "fat_pct": 12.1,
                                     "muscle_mass_kg": 56.94, "source": "withings", "note": "dopo il lungo"}
    assert log.rows[0].as_dict()["bmr_kcal"] == 1650


def test_derived_fat_values() -> None:
    r = _row(fat_pct=12.5)
    assert (r.fat_mass, r.fat_ratio, r.fat_free_mass_kg) == (8.8, 12.5, 61.6)
    r = _row(fat_mass_kg=13.66, weight_kg=68.82)
    assert (r.fat_ratio, r.fat_free_mass_kg) == (19.8, 55.16)
    assert _row().fat_free_mass_kg is None


# -- 2. loading never raises ------------------------------------------------------------------------------------------
def test_missing_and_empty_file(paths: Paths, clock: FakeClock) -> None:
    log = load_body_log(paths, _today(clock))
    assert (log.rows, log.problems, log.exists) == ([], [], False)
    _file(paths).write_text("", encoding="utf-8")
    log = load_body_log(paths, _today(clock))
    assert (log.rows, log.problems, log.exists, log.unreadable) == ([], [], True, None)


def test_spreadsheet_edits_are_read(paths: Paths, clock: FakeClock) -> None:
    """BOM, `;` with decimal commas, day-first dates, seconds, columns shuffled and one unknown column."""
    text = ("﻿Weight_KG;Date;Time;Fat_Pct;Mood;Source\r\n"
            "70,4;20/10/2026;07:12:40;12,1;bene;\r\n"
            "\r\n"
            "69,9;2026-10-21;;;stanco;withings\r\n")
    _file(paths).write_bytes(text.encode("utf-8"))
    log = load_body_log(paths, _today(clock))
    assert log.problems == [] and log.extra_columns == ["Mood"]
    a, b = log.rows
    assert (a.date, a.time, a.weight_kg, a.fat_pct, a.source, a.extra) == (
        date(2026, 10, 20), "07:12:40", 70.4, 12.1, "manual", {"Mood": "bene"})  # the seconds are kept
    assert (b.weight_kg, b.source, b.extra) == (69.9, "withings", {"Mood": "stanco"})

    _add(paths, clock, _row(date="2026-10-22", weight_kg=70.0))  # a save keeps the unknown column
    lines = _file(paths).read_text(encoding="utf-8").splitlines()
    assert lines[0] == HEADER + ",Mood"
    assert lines[1].endswith(",manual,,bene") and lines[2].endswith(",withings,,stanco")
    assert lines[3].endswith(",manual,,")


def test_broken_rows_are_reported_and_kept_on_rewrite(paths: Paths, clock: FakeClock) -> None:
    text = (f"{HEADER}\n"
            "2026-10-20,07:00,70.4,,,,,,,,,,manual,\n"
            "2026-10-21,07:00,7.04,,,,,,,,,,manual,virgola sbagliata\n"
            "ieri,,70.1,,,,,,,,,,manual,\n"
            "2026-10-22,07:00,70.2,,,,,,,,,,manual,nota, con una virgola in più\n")
    _file(paths).write_text(text, encoding="utf-8")
    log = load_body_log(paths, _today(clock))
    assert [r.date.day for r in log.rows] == [20, 22]
    assert log.rows[1].note == "nota, con una virgola in più"  # an unquoted comma in the last column is recovered
    assert log.problems == [
        f"{BODY_LOG_FILE}: riga 3 non valida (weight_kg: 7.04 is outside the accepted range 20-300)",
        f"{BODY_LOG_FILE}: riga 4 non valida (date: must be a date as YYYY-MM-DD, got 'ieri')",
    ]
    assert load_inputs(paths, _today(clock)).problems[-2:] == log.problems

    _add(paths, clock, _row(date="2026-10-19", weight_kg=70.0))
    lines = _file(paths).read_text(encoding="utf-8").splitlines()
    assert [ln[:10] for ln in lines[1:4]] == ["2026-10-19", "2026-10-20", "2026-10-22"]
    assert lines[3].endswith(',"nota, con una virgola in più"')
    assert lines[4:] == ["2026-10-21,07:00,7.04,,,,,,,,,,manual,virgola sbagliata",
                         "ieri,,70.1,,,,,,,,,,manual,"]  # kept as typed, after the valid rows
    assert len(load_body_log(paths, _today(clock)).problems) == 2


def test_many_broken_rows_are_summarised() -> None:
    text = HEADER + "\n" + "\n".join(f"2026-10-{d:02d},,999,,,,,,,,,,manual," for d in range(1, 9))
    log = parse_text(text, date(2026, 10, 28))
    assert len(log.problems) == 6 and log.problems[-1] == f"{BODY_LOG_FILE}: altre 3 righe non valide"
    assert len(log.kept) == 8


@pytest.mark.parametrize("content", [b"peso,giorno\n70,ieri\n", b"date,weight_kg,date\n", b"\xff\xfe\x00garbage"])
def test_an_unusable_file_is_reported_and_never_overwritten(paths: Paths, clock: FakeClock, content: bytes) -> None:
    _file(paths).write_bytes(content)
    log = load_body_log(paths, _today(clock))
    assert log.unreadable and len(log.problems) == 1 and log.problems[0].startswith(BODY_LOG_FILE)
    with pytest.raises(BodyLogError, match="fix it by hand"):
        _add(paths, clock, _row())
    assert _file(paths).read_bytes() == content and not paths.backups_dir.exists()


# -- 3. validation ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", list(body.NUMBERS))
def test_every_range_limit(name: str) -> None:
    lo, hi, _ = body.NUMBERS[name]
    for bad in (lo - 1 if lo >= 1 else lo - 0.1, hi + 1):
        with pytest.raises(BodyError) as exc:
            _row(**{name: bad})
        assert exc.value.field == name and "outside the accepted range" in exc.value.reason
    assert getattr(_row(**{name: lo}), name) == lo and getattr(_row(**{name: hi}), name) == hi


@pytest.mark.parametrize(("values", "field_name"), [
    ({"date": "2026-10-29"}, "date"),  # tomorrow for the fake clock
    ({"date": ""}, "date"),
    ({"weight_kg": None}, "weight_kg"),
    ({"weight_kg": "settanta"}, "weight_kg"),
    ({"weight_kg": True}, "weight_kg"),
    ({"time": "7.12"}, "time"),
    ({"time": "24:00"}, "time"),
    ({"source": "scale"}, "source"),
    ({"note": "x" * 121}, "note"),
    ({"fat": 12}, "fat"),
])
def test_invalid_values_name_their_field(values: dict[str, Any], field_name: str) -> None:
    with pytest.raises(BodyError) as exc:
        _row(**values)
    assert exc.value.field == field_name


def test_values_are_rounded_and_redacted() -> None:
    r = _row(weight_kg="70.456", fat_pct=12.36, bmr_kcal=1650.6, time="7:05", note="Bearer abcdefghijklmnopqrstuvwxyz0123")
    assert (r.weight_kg, r.fat_pct, r.bmr_kcal, r.time) == (70.46, 12.4, 1651, "07:05")
    assert r.note is not None and "abcdefghijklmnop" not in r.note


# -- 4. merge (§2.3) --------------------------------------------------------------------------------------------------
def test_same_key_completes_and_corrects_the_stored_row(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:12", weight_kg=74.2, source="withings"))
    res = _add(paths, clock, _row(time="07:12", weight_kg=72.4, fat_pct=12.1, source="withings")).results[0]
    assert res.status == "updated" and res.changes == {"weight_kg": [74.2, 72.4], "fat_pct": [None, 12.1]}
    res = _add(paths, clock, _row(time="07:12", weight_kg=72.4, source="withings")).results[0]
    assert res.status == "unchanged" and res.row.fat_pct == 12.1  # empty values keep the stored ones
    assert len(load_body_log(paths).rows) == 1


def test_the_same_weigh_in_under_another_key_is_merged(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:13", weight_kg=70.40, source="withings"))  # read from the website in the chat
    res = _add(paths, clock, _row(time="07:12", weight_kg=70.43, muscle_mass_kg=56.9,
                                  source="withings-export")).results[0]  # the same reading in the export
    assert res.status == "updated" and res.row.time == "07:12"  # the earlier time is kept
    assert res.changes["time"] == ["07:13", "07:12"] and res.changes["weight_kg"] == [70.4, 70.43]
    res = _add(paths, clock, _row(weight_kg=70.45)).results[0]  # dictated without a time: the same weigh-in
    assert res.status == "updated" and res.row.time == "07:12"
    assert res.changes == {"weight_kg": [70.43, 70.45], "source": ["withings-export", "manual"]}
    assert len(load_body_log(paths).rows) == 1


def test_two_readings_of_one_source_minutes_apart_stay_two(paths: Paths, clock: FakeClock) -> None:
    """The owner's export: two weigh-ins 93 seconds apart, 0.03 kg apart. Re-importing must change nothing."""
    pair = [_row(time="16:29", weight_kg=69.22, fat_mass_kg=13.15, source="withings-export"),
            _row(time="16:27", weight_kg=69.19, source="withings-export")]
    assert _add(paths, clock, *pair).counts()["added"] == 2
    for _ in range(2):
        assert _add(paths, clock, *pair).counts() == {"added": 0, "updated": 0, "unchanged": 2}
    assert [(r.time, r.weight_kg) for r in load_body_log(paths).rows] == [("16:27", 69.19), ("16:29", 69.22)]


def test_two_real_weigh_ins_of_one_day_stay_apart(paths: Paths, clock: FakeClock) -> None:
    res = _add(paths, clock, _row(time="07:12", weight_kg=70.4), _row(time="07:20", weight_kg=70.4),
               _row(time="19:30", weight_kg=71.2), _row(date="2026-10-21", weight_kg=70.4))
    assert [r.status for r in res.results] == ["added"] * 4
    assert [r.key for r in load_body_log(paths).rows] == [
        ("2026-10-20", "07:12"), ("2026-10-20", "07:20"), ("2026-10-20", "19:30"), ("2026-10-21", "")]


def test_replay_is_idempotent_and_does_not_touch_the_file(paths: Paths, clock: FakeClock) -> None:
    history = [_row(date=f"2026-10-{d:02d}", time="07:00", weight_kg=70 + d / 10) for d in range(1, 15)]
    assert _add(paths, clock, *history).counts()["added"] == 14
    before, mtime = _file(paths).read_bytes(), _file(paths).stat().st_mtime_ns
    clock.advance(minutes=5)
    res = _add(paths, clock, *history)
    assert res.counts() == {"added": 0, "updated": 0, "unchanged": 14} and not res.written
    assert _file(paths).read_bytes() == before and _file(paths).stat().st_mtime_ns == mtime
    assert len(body.list_backups(paths)) == 1  # the copy of the first write; the replay wrote nothing


# -- 5. writing -------------------------------------------------------------------------------------------------------
def test_atomic_write_keeps_a_local_copy_of_every_version(paths: Paths, clock: FakeClock) -> None:
    first = _add(paths, clock, _row())
    assert first.backup is not None and first.backup.parent == paths.backups_dir
    assert first.backup.name.startswith("body-log.bak-") and first.backup.read_bytes() == _file(paths).read_bytes()
    old = _file(paths).read_bytes()
    second = _add(paths, clock, _row(date="2026-10-21"))
    assert second.backup is not None and second.backup.read_bytes() == _file(paths).read_bytes()
    assert [p.read_bytes() for p in body.list_backups(paths)] == [old, _file(paths).read_bytes()]
    assert not list(paths.config_dir.glob("*.tmp")) and not (paths.config_dir / "backups").exists()


def test_a_version_written_elsewhere_is_backed_up_before_it_is_replaced(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row())
    with _file(paths).open("a", encoding="utf-8", newline="\n") as fh:  # a hand edit, or the other machine
        fh.write("2026-10-22,,70.1,,,,,,,,,,manual,a mano\n")
    edited = _file(paths).read_bytes()
    _add(paths, clock, _row(date="2026-10-23"))
    assert [p.read_bytes() for p in body.list_backups(paths)][1] == edited
    assert len(body.list_backups(paths)) == 3


def test_backups_rotate(paths: Paths, clock: FakeClock) -> None:
    for d in range(1, 8):
        add_rows(paths, [_row(date=f"2026-10-{d:02d}")], clock(), keep_backups=3)  # same second: numbered names
    names = [p.name for p in body.list_backups(paths)]
    stamp = clock().astimezone(UTC).strftime("%Y%m%d-%H%M%SZ")  # UTC, marked with Z
    assert names == [f"body-log.bak-{stamp}-{n}.csv" for n in (5, 6, 7)]  # 7 copies made, the newest 3 kept
    assert body.list_backups(paths)[-1].read_bytes() == _file(paths).read_bytes()  # the newest = the log
    add_rows(paths, [_row(date="2026-10-09")], clock(), keep_backups=0)
    assert len(body.list_backups(paths)) == 3


def test_concurrent_writers_lose_nothing(paths: Paths, clock: FakeClock) -> None:
    errors: list[BaseException] = []

    def worker(d: int) -> None:
        try:
            _add(paths, clock, _row(date=f"2026-10-{d:02d}", time="07:00"))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(d,)) for d in range(1, 13)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and len(load_body_log(paths).rows) == 12


# -- 6. the shared profile folder -------------------------------------------------------------------------------------
def test_the_log_travels_with_the_profile(paths: Paths, clock: FakeClock, tmp_path: Path) -> None:
    assert BODY_LOG_FILE in PROFILE_FILES
    _add(paths, clock, _row())
    drive = tmp_path / "drive"
    drive.mkdir()
    plan = profile.link(paths, drive / "coach")
    assert BODY_LOG_FILE in plan.in_local and (drive / "coach" / BODY_LOG_FILE).is_file()
    _add(paths, clock, _row(date="2026-10-21"))
    assert len(load_body_log(paths).rows) == 2 and len(body.parse_text(
        (paths.local_config_dir / BODY_LOG_FILE).read_text(encoding="utf-8")).rows) == 1  # writes go to the link

    for name in ("body-log (1).csv", "body-log.bak-20261208-071200.csv", "body-log.csv.tmp"):
        (drive / "coach" / name).write_text("x", encoding="utf-8")
    assert profile.conflict_copies(drive / "coach") == ["body-log (1).csv"]


def test_unreachable_shared_folder_refuses_the_write(paths: Paths, clock: FakeClock, tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    drive.mkdir()
    profile.link(paths, drive / "coach")
    (drive / "coach").rename(drive / "gone")
    assert load_body_log(paths).problems == []  # the profile problem already says it
    with pytest.raises(ProfileUnavailable):
        _add(paths, clock, _row())
    assert not (drive / "coach").exists()


def test_inputs_carry_the_log(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(), _row(date="2026-10-22", weight_kg=69.8))
    inp = load_inputs(paths, _today(clock))
    assert [r.weight_kg for r in inp.body.rows] == [70.4, 69.8] and inp.body.last() is inp.body.rows[-1]
    assert [r.weight_kg for r in inp.body.between(date(2026, 10, 21), date(2026, 10, 28))] == [69.8]


# -- 7. CLI -----------------------------------------------------------------------------------------------------------
def test_cli_add_then_show(paths: Paths) -> None:
    day = (date.today() - timedelta(days=1)).isoformat()
    args = ["body", "add", day, "72.4", "--time", "07:12", "--fat-pct", "12.1"]
    out = runner.invoke(app_cli, args)
    assert out.exit_code == 0, out.output
    assert out.output.strip() == f"added: {day} 07:12 72.4 kg"
    out = runner.invoke(app_cli, args)
    assert out.exit_code == 0 and out.output.strip() == f"unchanged: {day} 07:12 72.4 kg"
    out = runner.invoke(app_cli, ["body", "add", day, "72,6", "--time", "07:12"])
    assert out.output.strip() == f"updated: {day} 07:12 72.6 kg (weight_kg 72.4 -> 72.6)"

    out = runner.invoke(app_cli, ["body", "show"])
    assert out.exit_code == 0 and "1 weigh-ins" in out.output
    assert day in out.output and "72.6" in out.output and "12.1" in out.output
    data = json.loads(runner.invoke(app_cli, ["body", "show", "--json"]).output)
    assert data["total"] == 1 and data["rows"][0]["fat_pct"] == 12.1 and data["problems"] == []


def test_cli_add_rejects_bad_values(paths: Paths) -> None:
    out = runner.invoke(app_cli, ["body", "add", "2026-10-20", "700"])
    assert out.exit_code == 1 and "outside the accepted range" in out.output
    assert not _file(paths).exists()


def test_a_note_alone_does_not_change_the_source(paths: Paths, clock: FakeClock) -> None:
    """Phase 7.4b (D-101): the reason of a weigh-in, dictated later in the chat, lands on the row the scale gave."""
    _add(paths, clock, _row(time="07:12", weight_kg=70.4, fat_pct=15.5, source="withings"))
    res = _add(paths, clock, _row(weight_kg=70.4, note="pizza ieri sera")).results[0]  # manual, without a time
    assert res.status == "updated" and res.changes == {"note": [None, "pizza ieri sera"]}
    assert (res.row.source, res.row.time, res.row.fat_pct) == ("withings", "07:12", 15.5)
    assert _add(paths, clock, _row(weight_kg=70.4, note="pizza ieri sera")).results[0].status == "unchanged"
    res = _add(paths, clock, _row(time="07:12", weight_kg=70.4, note="pizza e birra")).results[0]
    assert res.changes == {"note": ["pizza ieri sera", "pizza e birra"]} and res.row.source == "withings"
    assert _add(paths, clock, _row(time="07:12", weight_kg=70.4, note="")).results[0].status == "unchanged"  # kept
    # a measure changes too: the source follows the row that brought it, as before
    res = _add(paths, clock, _row(time="07:12", weight_kg=70.5, note="riletta")).results[0]
    assert res.changes == {"weight_kg": [70.4, 70.5], "note": ["pizza e birra", "riletta"],
                           "source": ["withings", "manual"]}
    assert len(load_body_log(paths).rows) == 1


def test_write_retries_while_another_program_holds_the_file(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows: os.replace fails with PermissionError while an antivirus or the sync client has the file open."""
    real, calls = os.replace, []

    def busy(src: Any, dst: Any) -> None:
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(src, dst)

    def locked(src: Any, dst: Any) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(body.os, "replace", busy)
    monkeypatch.setattr(body, "REPLACE_WAIT_S", 0)
    target = paths.config_dir / "body-log.csv"
    body._write_atomic(target, "date,weight_kg\n")
    assert len(calls) == 3 and target.read_text(encoding="utf-8") == "date,weight_kg\n"
    monkeypatch.setattr(body.os, "replace", locked)
    with pytest.raises(PermissionError):
        body._write_atomic(target, "x")
    assert not target.with_name("body-log.csv.tmp").exists() and target.read_text(encoding="utf-8") != "x"


def test_replace_backs_off_for_about_two_seconds(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(body.os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError("locked")))
    monkeypatch.setattr(body.time, "sleep", waits.append)
    with pytest.raises(PermissionError):
        body._write_atomic(paths.config_dir / "body-log.csv", "x")
    assert len(waits) == body.REPLACE_ATTEMPTS - 1 and waits == sorted(waits) and waits[1] == 2 * waits[0]
    assert 1.5 <= sum(waits) <= 3.0


# -- 8. review of 2026-12-09 ------------------------------------------------------------------------------------------
def test_times_keep_their_seconds_and_sort_with_both_forms() -> None:
    assert body.parse_time("7:05:03") == "07:05:03" and body.parse_time("07:05") == "07:05"
    assert body.parse_time("07:05:00") == "07:05:00"  # kept as given
    for bad in ("07:05:60", "07:5", "07:05:3"):
        with pytest.raises(BodyError, match="HH:MM or HH:MM:SS"):
            body.parse_time(bad)
    log = parse_text(f"{HEADER}\n2026-10-20,07:01,70,,,,,,,,,,manual,\n2026-10-20,07:00:10,70,,,,,,,,,,manual,\n"
                     "2026-10-20,07:00,70.1,,,,,,,,,,manual,\n2026-10-20,,70.2,,,,,,,,,,manual,\n")
    assert [r.time for r in log.rows] == [None, "07:00", "07:00:10", "07:01"]


def test_two_readings_of_one_source_in_the_same_minute_stay_two(paths: Paths, clock: FakeClock) -> None:
    """Withings' export: 07:00:10 72.40 and 07:00:50 72.43. Seconds dropped, they became one row that flipped."""
    pair = [_row(time="07:00:50", weight_kg="72.43", source="withings-export"),
            _row(time="07:00:10", weight_kg="72.40", source="withings-export")]
    assert _add(paths, clock, *pair).counts()["added"] == 2
    for _ in range(2):
        assert _add(paths, clock, *pair).counts() == {"added": 0, "updated": 0, "unchanged": 2}
    assert [(r.time, r.weight_kg) for r in load_body_log(paths).rows] == [("07:00:10", 72.4), ("07:00:50", 72.43)]


@pytest.mark.parametrize("stored_kg", ["72.40", "72.43"])
def test_rows_stored_without_seconds_gain_them_once(paths: Paths, clock: FakeClock, stored_kg: str) -> None:
    """Migration: a log written before the seconds were kept holds one 07:00 row for the pair above (whichever
    weight won the flip). Re-importing the export restores the two readings, once, without duplicating anything."""
    _file(paths).write_text(f"{HEADER}\n2026-10-19,07:31,70.0,,,,,,,,,,withings-export,\n"
                            f"2026-10-20,07:00,{stored_kg},,,,,,,,,,withings-export,\n", encoding="utf-8")
    export = [_row(time="07:00:50", weight_kg="72.43", source="withings-export"),  # newest first, as exported
              _row(time="07:00:10", weight_kg="72.40", source="withings-export"),
              _row(date="2026-10-19", time="07:31:00", weight_kg="70.00", source="withings-export")]
    res = _add(paths, clock, *export)
    assert res.counts() == {"added": 1, "updated": 2, "unchanged": 0}
    upgraded = [r for r in res.results if r.status == "updated"]
    assert {tuple(r.changes) for r in upgraded} == {("time",)}  # nothing but the seconds
    assert ["2026-10-19", "07:31", "07:31:00"] in [[r.row.date.isoformat(), *r.changes["time"]] for r in upgraded]
    assert _add(paths, clock, *export).counts() == {"added": 0, "updated": 0, "unchanged": 3}
    assert [r.key for r in load_body_log(paths).rows] == [
        ("2026-10-19", "07:31:00"), ("2026-10-20", "07:00:10"), ("2026-10-20", "07:00:50")]


@pytest.mark.parametrize("chat_first", [True, False])
def test_a_chat_reading_without_seconds_is_the_export_reading(paths: Paths, clock: FakeClock,
                                                               chat_first: bool) -> None:
    chat = _row(time="07:12", weight_kg=72.4, source="withings")
    export = _row(time="07:12:34", weight_kg="72.43", fat_mass_kg="12.50", source="withings-export")
    _add(paths, clock, *([chat, export] if chat_first else [export, chat]))
    rows = load_body_log(paths).rows
    assert len(rows) == 1 and (rows[0].time, rows[0].weight_kg, rows[0].fat_mass_kg) == ("07:12:34", 72.43, 12.5)
    assert _add(paths, clock, chat, export).counts()["unchanged"] == 2


def test_rule_2_picks_the_closest_candidate(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:00", weight_kg=72.40, source="withings-export"),
         _row(time="07:01", weight_kg=72.43, source="withings-export"))
    res = _add(paths, clock, _row(time="07:02", weight_kg=72.43, source="withings")).results[0]
    assert res.status == "unchanged" and res.row.time == "07:01"  # the exact weight, not the first row of the day
    res = _add(paths, clock, _row(time="07:00", weight_kg=72.41, source="withings")).results[0]
    assert res.row.time == "07:00"  # no exact weight: the nearest time
    assert [r.weight_kg for r in load_body_log(paths).rows] == [72.41, 72.43]
    res = _add(paths, clock, _row(weight_kg="72.4", note="vestito")).results[0]  # no time: the nearest weight
    assert res.row.time == "07:00" and res.changes == {"note": [None, "vestito"]}  # 72.41 kept (precision)


@pytest.mark.parametrize("precise_first", [True, False])
def test_a_less_precise_reading_never_replaces_a_more_precise_one(paths: Paths, clock: FakeClock,
                                                                   precise_first: bool) -> None:
    precise = _row(time="07:00", weight_kg="72.43", fat_mass_kg="12.46", source="withings-export")
    rounded = _row(time="07:00", weight_kg="72.4", fat_mass_kg="12.5", source="withings-export")
    first, second = (precise, rounded) if precise_first else (rounded, precise)
    _add(paths, clock, first)
    res = _add(paths, clock, second).results[0]
    assert res.status == ("unchanged" if precise_first else "updated")
    stored = load_body_log(paths).rows
    assert len(stored) == 1 and (stored[0].weight_kg, stored[0].fat_mass_kg) == (72.43, 12.46)  # either order
    # a real correction, or a whole number, is still a change
    res = _add(paths, clock, _row(time="07:00", weight_kg="72.5", source="withings-export")).results[0]
    assert res.changes == {"weight_kg": [72.43, 72.5]}
    assert _add(paths, clock, _row(time="07:00", weight_kg=72, source="withings-export")).results[0].changes == {
        "weight_kg": [72.5, 72.0]}


def test_an_unquoted_decimal_comma_is_reported_not_misread(paths: Paths, clock: FakeClock) -> None:
    typed = "2026-10-21,07:00,72,4,,,,,,,,,,manual,"  # 72,4 without quotes: every cell after it shifts
    _file(paths).write_text(f"{HEADER}\n2026-10-20,07:00,70.2,,,,,,,,,,manual,dopo cena, poi dolce\n{typed}\n",
                            encoding="utf-8")
    log = load_body_log(paths, _today(clock))
    assert [(r.date.day, r.weight_kg, r.note) for r in log.rows] == [(20, 70.2, "dopo cena, poi dolce")]
    assert log.problems == [f"{BODY_LOG_FILE}: riga 3 non valida (cells: 15 cells for 14 columns: quote a value "
                            "that holds a comma, or use ; as the separator)"]
    _add(paths, clock, _row(date="2026-10-19"))
    assert _file(paths).read_text(encoding="utf-8").splitlines()[-1] == typed  # kept exactly as typed


def test_a_row_dated_tomorrow_is_a_normal_row(paths: Paths, clock: FakeClock) -> None:
    """The other machine, a time zone ahead, wrote tomorrow's weigh-in: not invalid, and never duplicated."""
    tomorrow = (_today(clock) + timedelta(days=1)).isoformat()
    _file(paths).write_text(f"{HEADER}\n{tomorrow},06:30,70.1,,,,,,,,,,withings,\n", encoding="utf-8")
    log = load_body_log(paths, _today(clock))
    assert log.problems == [] and log.kept == [] and [r.date.isoformat() for r in log.rows] == [tomorrow]
    for _ in range(2):
        _add(paths, clock, _row(date="2026-10-20"))
        _add(paths, clock, _row(date="2026-10-21"))
    assert _file(paths).read_text(encoding="utf-8").count(tomorrow) == 1
    far = (_today(clock) + timedelta(days=5)).isoformat()
    with _file(paths).open("a", encoding="utf-8") as fh:
        fh.write(f"{far},,70.0,,,,,,,,,,manual,\n")
    log = load_body_log(paths, _today(clock))
    assert len(log.rows) == 4 and log.problems == [f"{BODY_LOG_FILE}: riga 5 ha una data nel futuro ({far})"]


def test_an_excel_cp1252_file_is_read_and_saved_as_utf8(paths: Paths, clock: FakeClock) -> None:
    cp = f"{HEADER}\n2026-10-20,07:00,70.2,,,,,,,,,,manual,caffè e brioche\n".encode("cp1252")
    _file(paths).write_bytes(cp)
    log = load_body_log(paths, _today(clock))
    assert log.rows[0].note == "caffè e brioche" and log.encoding == "cp1252"
    assert len(log.problems) == 1 and "non è in UTF-8" in log.problems[0]
    res = _add(paths, clock, _row(date="2026-10-20", time="07:00", weight_kg=70.2))  # nothing changes, yet...
    assert res.written and res.recoded and res.counts()["unchanged"] == 1  # ... the file is re-encoded
    assert _file(paths).read_bytes().decode("utf-8").endswith("caffè e brioche\n")
    assert res.undo is not None and res.undo.read_bytes() == cp  # the original bytes are kept
    assert load_body_log(paths).problems == []


def test_a_file_in_no_known_encoding_says_how_to_fix_it(paths: Paths, clock: FakeClock) -> None:
    _file(paths).write_bytes(f"{HEADER}\n".encode() + b"2026-10-20,,70,,,,,,,,,,manual,\x81\x8d\xc3\n")
    log = load_body_log(paths, _today(clock))
    assert log.unreadable and "CSV UTF-8" in log.problems[0]
    with pytest.raises(BodyLogError, match="fix it by hand"):
        _add(paths, clock, _row())


def test_readers_wait_for_a_writer_of_the_same_process(paths: Paths, clock: FakeClock) -> None:
    """A reader holding the file open makes the writer's replace fail on Windows: readers take the same lock."""
    _add(paths, clock, _row())
    done = threading.Event()
    with body._THREAD_LOCK:  # what a writer holds
        t = threading.Thread(target=lambda: (load_body_log(paths), done.set()))
        t.start()
        assert not done.wait(0.3)
    assert done.wait(5)
    t.join()
    with body._locked(paths):  # re-entrant: the writer's own reload does not deadlock
        assert len(load_body_log(paths).rows) == 1


_WORKER = """
import datetime as dt, sys, time
from pathlib import Path
from garmin_coach import body
from garmin_coach.settings import Paths

home, wid, go, n = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])
real = body.parse_text
def slow(*a, **k):
    out = real(*a, **k)
    time.sleep(0.01)  # widen the read-modify-write window: without the file lock writes get lost
    return out
body.parse_text = slow
while not go.exists():
    time.sleep(0.005)
now = dt.datetime(2026, 10, 28, 10, 0, tzinfo=dt.UTC)
for i in range(n):
    row = body.make_row({"date": f"2026-10-{i + 1:02d}", "time": f"07:{wid:02d}", "weight_kg": 70 + wid})
    body.add_rows(Paths(home), [row], now)
"""


def test_writers_in_several_processes_lose_nothing(paths: Paths, tmp_path: Path) -> None:
    import subprocess
    import sys

    script, go = tmp_path / "worker.py", tmp_path / "go"
    script.write_text(_WORKER, encoding="utf-8")
    workers, each = 4, 6
    procs = [subprocess.Popen([sys.executable, str(script), str(paths.home), str(w), str(go), str(each)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) for w in range(workers)]
    go.write_text("", encoding="utf-8")
    for p in procs:
        _, errs = p.communicate(timeout=120)
        assert p.returncode == 0, errs.decode(errors="replace")
    rows = load_body_log(paths).rows
    assert len(rows) == workers * each and len({r.key for r in rows}) == workers * each


def test_replay_of_a_ten_year_import_is_fast(paths: Paths, clock: FakeClock) -> None:
    start = date(2016, 1, 1)
    rows = [make_row({"date": start + timedelta(days=i), "time": "07:00:00", "weight_kg": 70 + (i % 50) / 10,
                      "fat_mass_kg": 12.5, "muscle_mass_kg": 55.2, "source": "withings-export"}) for i in range(4000)]
    import time as _time

    t0 = _time.perf_counter()
    assert _add(paths, clock, *rows).counts()["added"] == 4000
    t1 = _time.perf_counter()
    assert _add(paths, clock, *rows).counts()["unchanged"] == 4000
    t2 = _time.perf_counter()
    assert t1 - t0 < 3.0 and t2 - t1 < 3.0  # were 10 s and 18 s with a scan of the log per row


# -- 6. merge rules: mirror of the migration, one batch, precision boundary, candidate order, fill-only -----------------
@pytest.mark.parametrize("source", ["manual", "withings", "withings-export"])
def test_a_reading_without_seconds_is_the_stored_reading_with_seconds(paths: Paths, clock: FakeClock,
                                                                       source: str) -> None:
    """Mirror of the migration rule: stored `07:00:30`, incoming `07:00` of the same source and weight."""
    _add(paths, clock, _row(time="07:00:30", weight_kg=72.4, source=source))
    before = _file(paths).read_bytes()
    res = _add(paths, clock, _row(time="07:00", weight_kg=72.4, source=source))
    assert res.counts() == {"added": 0, "updated": 0, "unchanged": 1} and not res.written
    assert [(r.time, r.weight_kg) for r in load_body_log(paths).rows] == [("07:00:30", 72.4)]
    assert _file(paths).read_bytes() == before


def test_the_mirror_migration_picks_the_closest_candidate(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:00:50", weight_kg="72.43", source="withings-export"),
         _row(time="07:00:10", weight_kg="72.40", source="withings-export"))
    res = _add(paths, clock, _row(time="07:00", weight_kg="72.4", source="withings-export")).results[0]
    assert res.status == "unchanged" and res.row.time == "07:00:10"  # the exact weight, as everywhere else
    assert len(load_body_log(paths).rows) == 2


def test_one_batch_never_folds_two_readings_into_one_row(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:00", weight_kg=72.4, source="withings"))
    batch = [_row(time="07:00:05", weight_kg="72.4", source="withings-export"),
             _row(time="07:00:50", weight_kg="72.43", fat_mass_kg="10.2", source="withings-export")]
    res = _add(paths, clock, *batch)
    assert [r.status for r in res.results] == ["updated", "added"]
    assert [(r.time, r.weight_kg, r.fat_mass_kg, r.source) for r in load_body_log(paths).rows] == [
        ("07:00:05", 72.4, None, "withings"), ("07:00:50", 72.43, 10.2, "withings-export")]
    before = _file(paths).read_bytes()
    replay = _add(paths, clock, *batch)  # the same batch again: nothing merges back, nothing is written
    assert replay.counts() == {"added": 0, "updated": 0, "unchanged": 2} and not replay.written
    assert _file(paths).read_bytes() == before


def test_a_stored_row_matched_in_a_batch_still_takes_the_same_time_again(paths: Paths, clock: FakeClock) -> None:
    """Two incoming rows with the very same time are one reading: both may merge into the same stored row."""
    _add(paths, clock, _row(time="07:00", weight_kg=72.4, source="withings"))
    pair = [_row(time="07:00:05", weight_kg="72.4", source="withings-export"),
            _row(time="07:00:05", weight_kg="72.4", fat_mass_kg="10.2", source="withings-export")]
    _add(paths, clock, *pair)
    assert [(r.time, r.fat_mass_kg) for r in load_body_log(paths).rows] == [("07:00:05", 10.2)]


def test_precision_rule_accepts_only_the_correct_rounding(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:00", weight_kg="72.45", source="withings-export"))
    res = _add(paths, clock, _row(time="07:00", weight_kg="72.5", source="withings-export")).results[0]
    assert res.status == "unchanged"  # 72.45 read with one decimal is 72.5 (half away from zero)
    res = _add(paths, clock, _row(time="07:00", weight_kg="72.4", source="withings-export")).results[0]
    assert res.status == "updated" and res.changes == {"weight_kg": [72.45, 72.4]}  # a correction, not a rounding


def test_precision_rule_in_the_reverse_order(paths: Paths, clock: FakeClock) -> None:
    _add(paths, clock, _row(time="07:00", weight_kg="72.5", source="withings-export"))
    res = _add(paths, clock, _row(time="07:00", weight_kg="72.45", source="withings-export")).results[0]
    assert res.status == "updated" and res.changes == {"weight_kg": [72.5, 72.45]}  # the more precise one corrects


def test_rule_2_candidate_order() -> None:
    def pick(stored: list[tuple[str | None, str]], time: str, weight: str) -> body.BodyRow | None:
        rows = [_row(time=t, weight_kg=w, source="withings-export") for t, w in stored]
        return body._find(rows, _row(time=time, weight_kg=weight, source="withings"))

    # (a) the exact weight wins even when farther in time
    a = pick([("07:02", "72.43"), ("07:01", "72.44"), ("07:00", "72.40")], "07:02:20", "72.40")
    assert a is not None and a.time == "07:00"
    # (b) equal time distance: the smaller weight difference
    b = pick([("07:00", "72.44"), ("07:02", "72.42"), ("07:03", "72.41")], "07:01", "72.40")
    assert b is not None and b.time == "07:02"
    # (c) a row without a time ranks after every timed one, even first in the file
    c = pick([(None, "72.41"), ("07:03", "72.42"), ("07:02", "72.43")], "07:01", "72.40")
    assert c is not None and c.time == "07:02"


def test_the_migration_rule_needs_the_same_source(paths: Paths, clock: FakeClock) -> None:
    """Other source: rule 2 decides (exact weight first), so the 07:01 row is taken, not the same-minute 07:00 one."""
    _add(paths, clock, _row(time="07:00", weight_kg="72.44", source="withings-export"),
         _row(time="07:01", weight_kg="72.40", source="withings-export"))
    res = _add(paths, clock, _row(time="07:00:10", weight_kg="72.4", source="withings")).results[0]
    assert res.status == "updated" and res.changes == {"time": ["07:01", "07:00:10"]}
    assert [(r.time, r.weight_kg) for r in load_body_log(paths).rows] == [("07:00", 72.44), ("07:00:10", 72.4)]


def test_fill_only_keeps_the_stored_source_time_and_extra_values(paths: Paths, clock: FakeClock) -> None:
    _file(paths).write_text(f"{HEADER},colour\n2026-10-20,07:05,72.4,,,,,,,,,,withings,,red\n", encoding="utf-8")
    # a copy row of another source, two minutes earlier, fills a value: the source and the time stay
    copy = make_row({"date": "2026-10-20", "time": "07:03", "weight_kg": 72.4, "fat_pct": 12.1, "source": "manual"})
    res = add_rows(paths, [copy], clock(), fill_only=True).results[0]
    assert res.status == "updated" and res.changes == {"fat_pct": [None, 12.1]} and res.conflicts == {}
    assert (res.row.time, res.row.source) == ("07:05", "withings")
    # a stored value of an unknown column is kept, the copy's value is listed
    other = make_row({"date": "2026-10-20", "time": "07:05", "weight_kg": 72.4}, extra={"colour": "blue"})
    res = add_rows(paths, [other], clock(), fill_only=True).results[0]
    assert res.status == "unchanged" and res.conflicts == {"colour": ["red", "blue"]}
    assert load_body_log(paths).rows[0].extra == {"colour": "red"}


@pytest.mark.parametrize("text", ["1,234.5", "1.234,5", "1,234,5"])
def test_a_thousands_separator_is_not_read_as_a_decimal_comma(text: str) -> None:
    with pytest.raises(BodyError, match="weight_kg: must be a number"):
        body.parse_number("weight_kg", text)
    with pytest.raises(BodyError, match="must be a number"):
        _row(weight_kg=text)
    assert body.parse_number("weight_kg", "72,4") == 72.4  # a lone decimal comma is still accepted
