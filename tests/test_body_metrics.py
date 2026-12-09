"""The body log, phase 7.2 (docs/PLAN-BODY.md §5, §6): metrics, the single accessor, the packs and the tools.
Offline; every weigh-in here is synthetic."""

from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fakes import FakeClock
from test_context import full  # noqa: F401 - a fixture
from test_mcp_tools import Fetchers, _key, make_app, warm

from garmin_coach import body
from garmin_coach.athlete import Inputs, load_inputs
from garmin_coach.body import BodyLog, BodyRow, make_row
from garmin_coach.context import builder, fmt, render
from garmin_coach.mcp import tools as tools_mod
from garmin_coach.mcp.tools import CoachService
from garmin_coach.metrics import body as bm
from garmin_coach.settings import BODY_LOG_FILE, Paths, Settings

TODAY = date(2026, 10, 28)  # FakeClock's local day
# Tokens of the brief's body section with every line present. ~90 without notes (the cap was 150 until phase 7.4b);
# 166 measured with a 120-character note on the newest reading and the "senza nota" line for the morning one.
BODY_SECTION_CAP = 180


def _row(day: date, kg: float, time_: str | None = "07:00", **kw: Any) -> BodyRow:
    return make_row({"date": day, "time": time_, "weight_kg": kg, **kw})


def _days(kgs: Iterable[float], end: date = TODAY, time_: str | None = "07:00", **kw: Any) -> list[BodyRow]:
    """One weigh-in a day, the last one on ``end``."""
    kgs = list(kgs)
    return [_row(end - timedelta(days=len(kgs) - 1 - i), kg, time_, **kw) for i, kg in enumerate(kgs)]


def _write_log(paths: Paths, rows: list[BodyRow]) -> None:
    (paths.config_dir / BODY_LOG_FILE).write_text(body.dump(BodyLog(rows=rows)), encoding="utf-8")


def _rep(rows: list[BodyRow]) -> list[bm.DayWeight]:
    return bm.representative(rows)


# -- 1. the representative weigh-in and the outlier guard --------------------------------------------------------
def test_the_morning_rule() -> None:
    d1, d2, d3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)
    reps = bm.representative([_row(d1, 71.0, "19:00"), _row(d1, 70.0, "07:30"), _row(d1, 70.5, None),
                              _row(d2, 71.2, "18:00"), _row(d2, 71.0, "14:00"), _row(d2, 70.9, None),
                              _row(d3, 70.4, None), _row(d3, 69.0, "02:30")])
    assert [(r.kg, r.morning) for r in reps] == [(70.0, True), (71.0, False), (69.0, False)]  # 02:30 is not morning
    assert bm.representative([_row(d1, 70.0, "02:30")], ("02:00", "11:00"))[0].morning


def test_the_outlier_guard() -> None:
    acc, exc = bm.screen(_rep(_days([70.0, 70.2, 69.9, 70.1, 70.0, 75.0, 70.1])))
    assert [d.kg for d in exc] == [75.0] and len(acc) == 6  # somebody else on the scale
    acc, exc = bm.screen(_rep(_days([70.0, 70.2, 72.0])))  # 2 previous days only: no guard
    assert not exc
    acc, exc = bm.screen(_rep(_days([70.0, 70.0, 70.0, 72.0])))  # 2.86 % away: within 3 %
    assert not exc
    acc, exc = bm.screen(_rep(_days([70.0, 70.0, 70.0, 72.0])), outlier_pct=2.5)  # settings.body.outlier_pct
    assert [d.kg for d in exc] == [72.0]


def test_a_real_change_is_accepted_again_after_a_few_weigh_ins() -> None:
    """D-098: the reference also counts excluded days, so a lasting change is not excluded for good."""
    acc, exc = bm.screen(_rep(_days([70.0] * 7 + [73.5] * 6)))  # +5 %: the 5th weigh-in moves the median of 7
    assert [d.kg for d in exc] == [73.5] * 4 and [d.kg for d in acc][-3:] == [70.0, 73.5, 73.5]
    rows = _days([70.0] * 5, end=TODAY - timedelta(days=20)) + [_row(TODAY, 75.0)]  # after a 20-day gap
    assert bm.screen(_rep(rows))[1] == []


# -- 2. trend, means, slope --------------------------------------------------------------------------------------
def test_gap_aware_smoothing() -> None:
    start = date(2026, 10, 1)
    assert bm.trend(_rep([_row(start, 70.0)])) == 70.0
    one_tau = bm.trend(_rep([_row(start, 70.0), _row(start + timedelta(days=7), 71.0)]))
    assert one_tau == round(70 + (1 - math.exp(-1)), 2) == 70.63
    two_tau = bm.trend(_rep([_row(start, 70.0), _row(start + timedelta(days=14), 71.0)]))
    assert two_tau == round(70 + (1 - math.exp(-2)), 2)  # a longer gap moves the trend further
    assert bm.trend([]) is None


def test_means_and_their_minimum_samples() -> None:
    s = bm.summarize(_days([70.0, 71.0]), TODAY)
    assert s is not None and "mean7_kg" not in s and "mean28_kg" not in s
    s = bm.summarize(_days([70.0, 71.0, 72.0]), TODAY)
    assert s is not None and s["mean7_kg"] == 71.0 and "mean28_kg" not in s
    s = bm.summarize(_days([70.0] * 4 + [72.0] * 4), TODAY)
    assert s is not None and s["mean28_kg"] == 71.0


def test_slope_on_a_known_line_and_its_minimum_samples() -> None:
    rows = _days([72.0 - 0.1 * i for i in range(28)])  # -0.1 kg a day
    kg, pct = bm.slope(bm.screen(_rep(rows))[0], TODAY) or (None, None)
    assert kg == -0.7 and pct == round(-0.7 / 70.65 * 100, 2)
    assert bm.slope(_rep(_days([70.0] * 7)), TODAY) is None  # 7 values
    short = [_row(TODAY - timedelta(days=d), 70.0) for d in range(0, 13, 1)][:8]  # 8 values over 7 days
    assert bm.slope(_rep(short), TODAY) is None
    sparse = [_row(TODAY - timedelta(days=2 * i), 70.0 - 0.01 * i) for i in range(8)]  # 8 values over 14 days
    assert bm.slope(_rep(sparse), TODAY) is not None


# -- 3. composition ---------------------------------------------------------------------------------------------
def _comp_rows(end: date, n: int, kg: float, fat_pct: float, time_: str = "07:00") -> list[BodyRow]:
    return [_row(end - timedelta(days=3 * i), kg, time_, fat_pct=fat_pct, muscle_mass_kg=55.0, water_pct=58.0)
            for i in range(n)]


def test_composition_uses_morning_weigh_ins_only_and_needs_eight_in_each_window() -> None:
    recent = _comp_rows(TODAY, 8, 70.0, 15.0)
    previous = _comp_rows(TODAY - timedelta(days=28), 8, 71.5, 17.0)
    s = bm.summarize(recent + previous, TODAY)
    assert s is not None
    assert s["composition"]["fat_pct"] == {"recent": 15.0, "previous": 17.0}
    assert s["composition"]["fat_mass_kg"] == {"recent": 10.5, "previous": 12.15}  # from the percentage
    assert s["composition"]["fat_free_mass_kg"] == {"recent": 59.5, "previous": 59.35}
    ch = s["change"]  # 28-day mean down by 1.5 kg: split into fat and lean
    assert ch["weight_kg"] == -1.5 and ch["fat_share"] == round(-1.65 / -1.5, 2) and ch["lean_share"] == -0.1
    # Evening weigh-ins never count for composition, and 7 morning values are not enough.
    evening = [replace_time(r, "19:00") for r in previous]
    assert "composition" not in (bm.summarize(recent + evening, TODAY) or {})
    assert "composition" not in (bm.summarize(recent[:7] + previous, TODAY) or {})


def replace_time(r: BodyRow, t: str) -> BodyRow:
    return make_row({**r.as_dict(), "time": t})


def test_watts_per_kilo() -> None:
    s = bm.summarize(_days([70.0] * 3), TODAY, ftp=245)
    assert s is not None and s["w_per_kg"] == 3.5
    assert "w_per_kg" not in (bm.summarize(_days([70.0] * 3), TODAY) or {})


# -- 4. flags: each one raised and not raised ----------------------------------------------------------------------
def _flags(rows: list[BodyRow], as_of: date = TODAY) -> str:
    s = bm.summarize(rows, as_of, include_flags=True)
    return " | ".join(s["flags"]) if s else ""


@pytest.mark.parametrize(("per_day", "flag"), [
    (-0.11, "calo rapido"),  # ≈ -1.1 % a week
    (-0.08, "calo veloce"),  # ≈ -0.8 % a week
    (-0.06, None),  # ≈ -0.6 % a week
    (0.06, "in aumento"),  # ≈ +0.6 % a week
    (0.04, None),  # ≈ +0.4 % a week
])
def test_slope_flags(per_day: float, flag: str | None) -> None:
    text = _flags(_days([70.0 + per_day * i for i in range(28)]))
    for name in ("calo rapido", "calo veloce", "in aumento"):
        assert (name in text) == (name == flag), text


def test_fluid_swing_flag() -> None:
    base = [70.0, 70.1, 70.0, 69.9, 70.0]
    assert "variazione di liquidi" in _flags(_days([*base, 71.1]))  # +1.6 % on the day before
    assert "variazione di liquidi" not in _flags(_days([*base, 70.9]))  # +1.3 %
    gap = _days(base, end=TODAY - timedelta(days=2)) + [_row(TODAY, 71.1)]  # not the day before: no swing
    assert "variazione di liquidi" not in _flags(gap)
    # Yesterday afternoon, this morning: a kilo less overnight is ordinary (the owner's first two weigh-ins).
    evening = _days(base[:-1], end=TODAY - timedelta(days=2)) + [_row(TODAY - timedelta(days=1), 70.0, "16:27"),
                                                                 _row(TODAY, 68.82, "09:31")]
    assert "variazione di liquidi" not in _flags(evening)


def test_lean_share_flag() -> None:
    def rows(fat_recent: float) -> list[BodyRow]:
        return _comp_rows(TODAY, 8, 70.0, fat_recent) + _comp_rows(TODAY - timedelta(days=28), 8, 71.5, 15.5)

    assert "massa magra" in _flags(rows(15.9))  # fat mass 11.08 -> 11.13: the whole loss is lean
    assert "massa magra" not in _flags(rows(14.5))  # fat mass 11.08 -> 10.15: mostly fat
    # fat mass up while the weight goes down: a "share" above the whole loss is said in words, not as "103%"
    assert "tutto di massa magra e con la massa grassa in aumento" in _flags(rows(15.9))


def test_excluded_readings_flag() -> None:
    assert "1 pesata esclusa" in _flags(_days([70.0, 70.1, 69.9, 70.0, 78.0, 70.0]))
    old = _days([70.0, 70.1, 69.9, 70.0, 78.0, 70.0], end=TODAY - timedelta(days=14))
    assert "esclus" not in _flags(old + [_row(TODAY, 70.0)])  # older than 14 days


def test_old_weigh_in_flag_only_for_the_log(paths: Paths, conn: sqlite3.Connection, clock: FakeClock) -> None:
    _write_log(paths, [_row(TODAY - timedelta(days=11), 70.0)])
    pack = builder.build(conn, load_inputs(paths, TODAY), clock=clock)
    assert "Ultima pesata 11 giorni fa: le tendenze del peso non sono aggiornate" in pack.flags
    _write_log(paths, [_row(TODAY - timedelta(days=10), 70.0)])
    assert not any("Ultima pesata" in f for f in builder.build(conn, load_inputs(paths, TODAY), clock=clock).flags)
    (paths.config_dir / BODY_LOG_FILE).unlink()  # Garmin's weigh-ins are nobody's log: an old one is not a flag
    _garmin(conn, ((TODAY - timedelta(days=30)).isoformat(), 70.0))
    pack = builder.build(conn, load_inputs(paths, TODAY), clock=clock)
    assert pack.body and pack.body["source"] == "garmin" and not any("Ultima pesata" in f for f in pack.flags)


def test_the_last_weigh_in_is_the_newest_one_and_an_outlier_does_not_refresh_the_trends(
        paths: Paths, conn: sqlite3.Connection, clock: FakeClock) -> None:
    rows = _days([70.0] * 5, end=TODAY - timedelta(days=12)) + [_row(TODAY, 78.0, "19:40")]
    s = bm.summarize(rows, TODAY)
    assert s is not None and s["last"] == {"date": TODAY.isoformat(), "time": "19:40", "weight_kg": 78.0,
                                           "source": "manual"} and s["days_since_last"] == 0
    assert s["trend_kg"] == 70.0 and s["trend_date"] == (TODAY - timedelta(days=12)).isoformat()
    assert s["excluded"] == [{"date": TODAY.isoformat(), "weight_kg": 78.0}]
    _write_log(paths, rows)
    flags = builder.build(conn, load_inputs(paths, TODAY), clock=clock).flags
    assert ("Ultima pesata accettata 12 giorni fa (le più recenti sono escluse come anomale): le tendenze del peso "
            "non sono aggiornate") in flags


# -- 5. the single accessor ------------------------------------------------------------------------------------
def _garmin(conn: sqlite3.Connection, *rows: tuple[str, float]) -> None:
    conn.executemany("INSERT INTO weight (ts_gmt, date, weight_g, source) VALUES (?, ?, ?, 'weight.all')",
                     [(f"{d}T06:00:00", d, kg * 1000) for d, kg in rows])


def test_source_precedence(paths: Paths, conn: sqlite3.Connection) -> None:
    assert body.weigh_ins(conn, load_inputs(paths)) == ([], None)
    (paths.config_dir / "athlete.yaml").write_text("weight_kg: 72\nweight_date: 2026-09-09\n", encoding="utf-8")
    rows, src = body.weigh_ins(conn, load_inputs(paths))
    assert src == "athlete.yaml" and [(r.date, r.weight_kg) for r in rows] == [(date(2026, 9, 9), 72.0)]
    _garmin(conn, ("2026-10-20", 9.0))  # only a broken reading: Garmin is not a source
    assert body.weigh_ins(conn, load_inputs(paths))[1] == "athlete.yaml"
    _garmin(conn, ("2026-10-21", 70.3), ("2026-10-26", 70.1))
    rows, src = body.weigh_ins(conn, load_inputs(paths), date(2026, 10, 25))
    assert src == "garmin" and [r.weight_kg for r in rows] == [70.1]
    # A log without a valid row (here: one broken row) is not a source either: Garmin still answers.
    (paths.config_dir / BODY_LOG_FILE).write_text("date,weight_kg\n2026-10-27,7.1\n", encoding="utf-8")
    inputs = load_inputs(paths)
    assert body.weigh_ins(conn, inputs)[1] == "garmin" and len(inputs.body.problems) == 1
    _write_log(paths, [_row(date(2026, 10, 1), 69.0)])
    rows, src = body.weigh_ins(conn, load_inputs(paths), date(2026, 10, 25))
    assert (rows, src) == ([], "body-log")  # the log wins whatever the range: no mixing of sources


# -- 6. packs --------------------------------------------------------------------------------------------------
def test_brief_without_weight_has_no_section(paths: Paths, settings: Settings, conn: sqlite3.Connection,
                                             clock: FakeClock) -> None:
    pack, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False,
                                          names=("daily-brief", "last-28d"))
    assert pack.body is None and "Peso e composizione" not in texts["daily-brief"]
    assert "**Peso:** nessun dato." in texts["last-28d"]


def _real_looking_log() -> list[BodyRow]:
    """56 days of morning weigh-ins with composition, a slow loss, plus some evening readings without it."""
    rows = [_row(TODAY - timedelta(days=55 - i), round(71.5 - 0.03 * i, 2), "07:10",
                 fat_pct=round(16.5 - 0.02 * i, 1), muscle_mass_kg=55.2, water_pct=58.4) for i in range(56)]
    rows += [_row(TODAY - timedelta(days=2 * i), 70.9, "19:30") for i in range(10)]
    return rows


def test_brief_with_the_body_log(full, paths: Paths, settings: Settings, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    _write_log(paths, _real_looking_log())
    pack, texts = render.build_and_render(full, paths, settings, clock=clock, write=False,
                                          names=("daily-brief", "last-28d", "athlete"))
    daily = texts["daily-brief"]
    assert "## Peso e composizione (registro pesate)" in daily
    assert "Ultima pesata 28/10 19:30: 70.9 kg." in daily  # today: no "giorni fa"; the evening one is the newest
    # The trend lags a steady loss of 0.03 kg/day by 0.03 × (1 − α)/α ≈ 0.195 kg, α = 1 − e^(−1/7): 69.85 + 0.195.
    assert "Tendenza 70.0 kg · media 7 g 69.9 · 28 g 70.2 · pendenza -0.21 kg/settimana (-0.3%) · 3.50 W/kg." in daily
    assert "Composizione (pesate del mattino, 28 g contro i 28 precedenti): grasso 16.2 → 15.7%" in daily
    assert daily.index("## Recupero") < daily.index("## Peso e composizione") < daily.index("## Attività")
    assert pack.body and pack.body["source"] == "body-log" and pack.body["weigh_ins"] == 66
    section = daily[daily.index("## Peso e composizione"):daily.index("## Attività")]
    assert fmt.approx_tokens(section) <= BODY_SECTION_CAP
    assert "| Pesate | Peso medio | Grasso % | Muscoli kg |" in texts["last-28d"]
    assert "massa grassa" in texts["last-28d"] and "**Peso:**" not in texts["last-28d"]
    assert "70.0 kg (tendenza al 28/10, registro pesate)" in texts["athlete"]


def test_brief_shows_the_fat_mass_when_the_scale_gives_no_percentage(paths: Paths, settings: Settings,
                                                                     conn: sqlite3.Connection,
                                                                     clock: FakeClock) -> None:
    _write_log(paths, [_row(TODAY, 70.4, "07:31", fat_mass_kg=12.5, muscle_mass_kg=53.1, source="withings-export")])
    _, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False, names=("daily-brief",))
    assert "Ultima pesata 28/10 07:31: 70.4 kg, massa grassa 12.5 kg, muscoli 53.1 kg." in texts["daily-brief"]
    _write_log(paths, [_row(TODAY, 70.4, "07:31", fat_pct=17.8, fat_mass_kg=12.5)])
    _, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False, names=("daily-brief",))
    assert "70.4 kg, grasso 17.8%." in texts["daily-brief"]  # not both


def test_brief_with_garmin_weigh_ins_only(paths: Paths, settings: Settings, conn: sqlite3.Connection,
                                          clock: FakeClock) -> None:
    _garmin(conn, *[((TODAY - timedelta(days=d)).isoformat(), 70.0) for d in (1, 3, 5, 9, 12)])
    pack, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False,
                                          names=("daily-brief", "athlete"))
    assert "## Peso e composizione (Garmin)" in texts["daily-brief"]
    assert "Ultima pesata 27/10" in texts["daily-brief"] and "(ieri): 70.0 kg." in texts["daily-brief"]
    assert "70.0 kg (tendenza al 27/10, Garmin)" in texts["athlete"]
    assert not any("Ultima pesata" in f for f in pack.flags)


def test_garmin_weigh_ins_never_ask_for_a_note(paths: Paths, settings: Settings, conn: sqlite3.Connection,
                                               clock: FakeClock) -> None:
    """Recording the answer would create body-log.csv with one row, and the log, once it has a valid row, replaces
    Garmin's weigh-ins as the source of every trend (D-097)."""
    for d, kg in [*((n, 70.0) for n in (5, 4, 3, 2, 1)), (0, 71.2)]:  # 07:00 local, whatever the machine's zone
        day = TODAY - timedelta(days=d)
        gmt = datetime(day.year, day.month, day.day, 7).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        conn.execute("INSERT INTO weight (ts_gmt, date, weight_g, source) VALUES (?, ?, ?, 'weight.all')",
                     (gmt, day.isoformat(), kg * 1000))
    rows, source = body.weigh_ins(conn, Inputs(), None, TODAY)
    assert source == "garmin" and len(rows) == 6 and rows[-1].time == "07:00"
    assert bm.summarize(rows, TODAY, own_log=True)["unexplained"]["pct"] == 1.7  # the same rows in a log would ask
    pack, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False, names=("daily-brief",))
    assert pack.body and pack.body["source"] == "garmin" and "unexplained" not in pack.body
    assert "senza nota" not in texts["daily-brief"]
    from garmin_coach.dashboard import build as dashboard

    assert "unexplained" not in dashboard.payload(conn, paths, settings, clock=clock)["body"]["summary"]


def test_full_state_and_body_block_fit_the_daily_budget(full, paths: Paths, settings: Settings,  # type: ignore[no-untyped-def]  # noqa: F811
                                                        clock: FakeClock) -> None:
    from test_context import test_full_state_fits_the_daily_budget as with_state

    rows = [_row(r.date, r.weight_kg, r.time, fat_pct=r.fat_pct, fat_mass_kg=11.11, muscle_mass_kg=55.55,
                 bone_mass_kg=2.95, water_pct=58.4, bmi=22.9, note="dopo la corsa lunga, molto sudato")
            for r in _real_looking_log() if r.time == "07:10" and r.date != TODAY]
    # the body section at its longest (phase 7.4b): a morning weigh-in far from the trend without a note, then an
    # evening one with a note of the maximum length
    rows += [_row(TODAY, 71.3, "07:10", fat_pct=15.4, muscle_mass_kg=55.55, water_pct=58.4),
             _row(TODAY, 71.6, "19:30", fat_pct=15.6, muscle_mass_kg=55.55, water_pct=58.4, note="n" * 120)]
    _write_log(paths, rows)
    with_state(full, paths, settings, clock)  # the coaching state near its cap, then the budget assertion


def test_past_date_brief_is_computed_as_of_that_day(warmed_log) -> None:  # type: ignore[no-untyped-def]
    svc = warmed_log
    now = svc.get_daily_brief()["body"]
    past = svc.get_daily_brief(date_="2026-10-10")["body"]
    assert now["last"]["date"] == "2026-10-28" and past["last"]["date"] == "2026-10-10"
    assert past["weigh_ins"] < now["weigh_ins"] and past["trend_kg"] > now["trend_kg"]
    assert "flags" not in now  # they are in the brief's flags
    assert svc.get_daily_brief(date_="2026-08-01").get("body") is None  # before the first weigh-in


def test_render_with_a_ten_year_log_is_fast(full, paths: Paths, settings: Settings, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    start = TODAY - timedelta(days=3999)
    rows = [_row(start + timedelta(days=i), 70.0 + math.sin(i / 30), "07:00", fat_pct=15.0, muscle_mass_kg=55.0)
            for i in range(4000)]
    _write_log(paths, rows)
    render.build_and_render(full, paths, settings, clock=clock)  # metrics computed once
    t0 = time.perf_counter()
    render.build_and_render(full, paths, settings, clock=clock, names=("daily-brief",), write=False)
    assert time.perf_counter() - t0 < 1.0


# -- 7. tools ---------------------------------------------------------------------------------------------------
@pytest.fixture
def warmed_log(paths: Paths, settings: Settings, clock: FakeClock,
               monkeypatch: pytest.MonkeyPatch) -> CoachService:
    monkeypatch.setattr(tools_mod, "key_file_status", lambda: _key("file"))
    warm(paths, settings, clock)
    _write_log(paths, _real_looking_log())
    return CoachService(make_app(paths, settings, clock, Fetchers()))


def test_get_weight_from_the_log_makes_no_garmin_call(warmed_log, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    svc = warmed_log
    fetchers: Fetchers = svc.app.fetcher  # type: ignore[assignment]
    clock.advance(days=10)  # every tier stale: a gated tool would refresh
    r = svc.get_weight(start="2026-10-20", end="2026-10-28")
    assert "error" not in r, r
    assert r["source"] == "body-log" and "freshness" not in r and fetchers.calls == 0
    assert r["weigh_ins"][0] == {"date": "2026-10-20", "time": "07:10", "weight_kg": 70.09, "fat_pct": 15.6,
                                 "muscle_mass_kg": 55.2, "water_pct": 58.4, "source": "manual"}  # day 47 of 56
    assert len(r["weigh_ins"]) == 9 + 5  # 9 mornings and 5 evenings from 20/10 to 28/10
    s = r["summary"]
    assert s["last"]["date"] == "2026-10-28" and s["trend_kg"] == 70.05 and s["slope_kg_week"] == -0.21
    assert s["last"]["time"] == "19:30"  # the newest weigh-in, not the morning one the trends use
    assert "weeks" not in s and "flags" not in s and s["composition"]["fat_pct"]["recent"] == 15.7


def test_get_weight_without_a_log_reads_garmin_through_the_gate(paths: Paths, settings: Settings,
                                                                clock: FakeClock,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_mod, "key_file_status", lambda: _key("file"))
    warm(paths, settings, clock)
    svc = CoachService(make_app(paths, settings, clock, Fetchers()))
    r = svc.get_weight()
    assert r["source"] == "garmin" and "freshness" in r and r["weigh_ins"]
    assert {w["source"] for w in r["weigh_ins"]} == {"garmin"} and r["summary"]["trend_kg"] == 72.4


def test_body_log_resource_is_the_file_verbatim(warmed_log) -> None:  # type: ignore[no-untyped-def]
    svc = warmed_log
    assert svc.knowledge_text("body-log") == (svc.app.paths.config_dir / BODY_LOG_FILE).read_text(encoding="utf-8")
    (svc.app.paths.config_dir / BODY_LOG_FILE).unlink()
    assert "not found" in svc.knowledge_text("body-log")


def test_the_accessor_gives_garmin_times_in_local_time(conn: sqlite3.Connection) -> None:
    """Garmin's GMT timestamps follow the same rule as the import: local time, left out on another day."""
    _garmin(conn, ("2026-10-21", 70.3))
    rows, _ = body.weigh_ins(conn, Inputs())
    local = datetime(2026, 10, 21, 6, 0, tzinfo=UTC).astimezone()
    assert rows[0].time == (local.strftime("%H:%M") if local.date() == date(2026, 10, 21) else None)


def test_a_log_without_a_valid_row_does_not_hide_garmin_and_its_problems_are_reported(
        paths: Paths, settings: Settings, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_mod, "key_file_status", lambda: _key("file"))
    warm(paths, settings, clock)  # the fake Garmin's weekly weigh-ins are in the cache
    (paths.config_dir / BODY_LOG_FILE).write_text("date,time,weight_kg,source,note\n2026-10-27,07:00,7.1,manual,\n",
                                                  encoding="utf-8")
    svc = CoachService(make_app(paths, settings, clock, Fetchers()))
    problem = "body-log.csv: riga 2 non valida (weight_kg: 7.1 is outside the accepted range 20-300)"
    r = svc.get_weight()
    assert r["source"] == "garmin" and r["weigh_ins"] and "freshness" in r and r["problems"] == [problem]
    brief = svc.get_daily_brief()
    assert brief["body"]["source"] == "garmin" and any(problem in f for f in brief["flags"])


# -- phase 7.4b: notes on weigh-ins ------------------------------------------------------------------------------------
def test_unexplained_weigh_in() -> None:
    base = [70.0] * 5  # the mornings before: their median is 70.0

    def unexplained(rows: list[BodyRow], as_of: date = TODAY) -> dict[str, Any] | None:
        s = bm.summarize(rows, as_of, own_log=True)
        return s.get("unexplained") if s else None

    assert unexplained(_days([*base, 70.84])) == {"date": TODAY.isoformat(), "time": "07:00", "weight_kg": 70.84,
                                                  "ref_kg": 70.0, "delta_kg": 0.84, "pct": 1.2}  # NOTE_ASK_PCT
    assert unexplained(_days([*base, 70.83])) is None  # +1.19 %
    assert unexplained(_days([*base, 69.1])) == {"date": TODAY.isoformat(), "time": "07:00", "weight_kg": 69.1,
                                                 "ref_kg": 70.0, "delta_kg": -0.9, "pct": -1.3}
    # only for the athlete's own log: answering it writes body-log.csv, which would replace Garmin's weigh-ins as
    # the source of every trend
    s = bm.summarize(_days([*base, 70.9]), TODAY)
    assert s is not None and "unexplained" not in s
    noted = _days(base, end=TODAY - timedelta(days=1)) + [_row(TODAY, 70.9, note="pizza ieri sera")]
    assert unexplained(noted) is None  # it has its reason
    yesterday = TODAY - timedelta(days=1)
    assert unexplained(_days([*base, 70.9], end=yesterday)) is None  # today only: the question is not repeated
    assert unexplained(_days([*base, 70.9], end=yesterday), yesterday)["date"] == yesterday.isoformat()  # as of then
    assert unexplained(_days([*base, 70.9]), yesterday) is None  # a past-date summary does not see today's
    assert unexplained(_days([*base, 73.0])) is None  # excluded as an outlier: the "excluded readings" flag has it
    assert unexplained([_row(TODAY, 75.0)]) is None and unexplained(_days([70.0, 70.9])) is None  # two mornings needed
    # a steady loss is not "something different": 0.1 kg a day against the median of the last three mornings
    assert unexplained(_days([71.0, 70.9, 70.8, 70.7, 70.6, 70.5])) is None
    # nor is the first weigh-in after weeks away, whatever happened to the weight meanwhile
    assert unexplained(_days([74.0] * 5, end=TODAY - timedelta(days=30)) + [_row(TODAY, 71.0)]) is None
    assert unexplained(_days([74.0] * 5, end=TODAY - timedelta(days=8)) + [_row(TODAY, 72.9)]) is None  # one in 7 days
    # one odd morning among the last three does not move the reference (median 70.0, not the mean 70.5)
    odd = _days([70.0, 70.0, 70.0], end=TODAY - timedelta(days=2)) + [_row(yesterday, 71.5, note="pizza")]
    assert unexplained([*odd, _row(TODAY, 70.9)]) == {"date": TODAY.isoformat(), "time": "07:00", "weight_kg": 70.9,
                                                      "ref_kg": 70.0, "delta_kg": 0.9, "pct": 1.3}
    # unusual for this athlete: after two weeks of a kilo up and down every other day, one more kilo is not asked
    # about (+1.4 %, under twice the standard deviation of his own deviations), while on a quiet log it is
    assert unexplained(_days([70.0, 71.0] * 8 + [70.0, 71.0])) is None
    assert unexplained(_days([70.0] * 17 + [71.0]))["pct"] == 1.4
    # days with a note are explained, not usual: three noted pizzas in the month do not hide the fourth
    month = [_row(TODAY - timedelta(days=18 - i), 71.5 if i in (3, 8, 13) else 70.0,
                  note="pizza" if i in (3, 8, 13) else None) for i in range(18)]
    assert unexplained([*month, _row(TODAY, 71.0)])["pct"] == 1.4
    # mornings only, on both sides: an evening or untimed reading is not compared, and is not a reference
    before = _days(base, end=yesterday)
    assert unexplained([*before, _row(TODAY, 71.2, "20:00")]) is None
    assert unexplained([*before, _row(TODAY, 71.2, None)]) is None
    assert unexplained(_days(base, end=yesterday, time_="20:00") + [_row(TODAY, 70.9)]) is None
    # the day's representative weigh-in counts (the morning one), not a later reading
    assert unexplained([*before, _row(TODAY, 70.1), _row(TODAY, 71.2, "20:00")]) is None
    assert unexplained([*before, _row(TODAY, 70.9, "07:05"), _row(TODAY, 71.4, "20:00", note="dopo cena")]) == {
        "date": TODAY.isoformat(), "time": "07:05", "weight_kg": 70.9, "ref_kg": 70.0, "delta_kg": 0.9, "pct": 1.3}


def test_fluid_swing_flag_quotes_the_note() -> None:
    base = _days([70.0, 70.1, 70.0, 69.9, 70.0], end=TODAY - timedelta(days=1))
    flag = _flags([*base, _row(TODAY, 71.1, note="pizza ieri sera")])
    assert "non di massa; nota della pesata: «pizza ieri sera»" in flag
    assert "nota della pesata" not in _flags([*base, _row(TODAY, 71.1)])


def _body_section(paths: Paths, settings: Settings, conn: sqlite3.Connection, clock: FakeClock) -> str:
    _, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False, names=("daily-brief",))
    daily = texts["daily-brief"]
    return daily[daily.index("## Peso e composizione"):daily.index("## Attività")]


def test_brief_shows_the_note_or_asks_for_one(paths: Paths, settings: Settings, conn: sqlite3.Connection,
                                              clock: FakeClock) -> None:
    base = _days([70.0] * 5, end=TODAY - timedelta(days=1))
    _write_log(paths, [*base, _row(TODAY, 70.9, "07:05", fat_pct=15.0, note="pizza ieri sera")])
    section = _body_section(paths, settings, conn, clock)
    assert "Ultima pesata 28/10 07:05: 70.9 kg, grasso 15.0%. Nota: «pizza ieri sera»." in section
    assert "senza nota" not in section
    _write_log(paths, [*base, _row(TODAY, 70.9, "07:05")])
    pack, texts = render.build_and_render(conn, paths, settings, clock=clock, write=False, names=("daily-brief",))
    assert ("Pesata del 28/10 07:05 senza nota: 70.9 kg, +0.90 kg (+1.3%) rispetto alle pesate delle mattine prima "
            "(mediana 70.00 kg).") in texts["daily-brief"]
    # the numbers add up also when the median falls between two weigh-ins: 70.05 + 0.85 = 70.9
    _write_log(paths, [_row(TODAY - timedelta(days=2), 70.0), _row(TODAY - timedelta(days=1), 70.1), _row(TODAY, 70.9)])
    assert "70.9 kg, +0.85 kg (+1.2%) rispetto alle pesate delle mattine prima (mediana 70.05 kg)." in (
        _body_section(paths, settings, conn, clock))
    _write_log(paths, [*base, _row(TODAY, 70.9, "07:05")])
    assert "Nota:" not in texts["daily-brief"]
    assert pack.body and pack.body["unexplained"] == {"date": "2026-10-28", "time": "07:05", "weight_kg": 70.9,
                                                      "ref_kg": 70.0, "delta_kg": 0.9, "pct": 1.3}
    _write_log(paths, [*base, _row(TODAY, 70.3, "07:05")])  # an ordinary morning: neither line
    section = _body_section(paths, settings, conn, clock)
    assert "senza nota" not in section and "Nota:" not in section


def test_body_section_stays_within_its_cap_with_the_longest_note(full, paths: Paths, settings: Settings,  # type: ignore[no-untyped-def]  # noqa: F811
                                                                 clock: FakeClock) -> None:
    """Every line present. The note (120 characters at most) and the "senza nota" line are about two weigh-ins only
    when the newest reading is an evening one: that is the worst case measured here."""
    rows = [r for r in _real_looking_log() if r.date != TODAY]
    rows += [_row(TODAY, 71.3, "07:10", fat_pct=15.4, muscle_mass_kg=55.2, water_pct=58.4),  # +1.9 %, no note
             _row(TODAY, 71.6, "19:30", fat_pct=15.6, muscle_mass_kg=55.2, water_pct=58.4, note="n" * 120)]
    _write_log(paths, rows)
    section = _body_section(paths, settings, full, clock)
    assert "senza nota" in section and "Nota: «" + "n" * 120 + "»." in section and "Composizione" in section
    assert "pendenza" in section and "W/kg" in section
    assert fmt.approx_tokens(section) <= BODY_SECTION_CAP
