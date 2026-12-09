"""Dashboard: numbers, sentences and the HTML page, against the fake account. No network, no browser."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeClock
from test_body_metrics import _real_looking_log, _row, _write_log
from test_context import full  # noqa: F401 - fixture: fake account + inputs, history and tiers loaded
from test_mcp_tools import _key_present, warmed  # noqa: F401 - fixtures: key file present (autouse), warmed service

from garmin_coach.athlete import Inputs, load_inputs
from garmin_coach.dashboard import build, data, insights
from garmin_coach.mcp.tools import CoachService
from garmin_coach.metrics import body as body_metrics
from garmin_coach.settings import BodySettings, Paths, Settings

TODAY = date(2026, 10, 28)  # the fake clock's day


# -- pure parts -----------------------------------------------------------------------------------------------------
def test_split_domains_shares_a_crossed_bin_in_proportion() -> None:
    # bins: <100, 100-120, 120-140, 140-160, >160; thresholds 130 and 150 cut the 3rd and 4th bins in half
    low, mid, high = data.split_domains([10, 20, 40, 60, 30], [100, 120, 140, 160], 130, 150)
    assert (low, mid, high) == (50, 50, 60)
    assert data.split_domains([0, 0, 0], [100, 120], 300, 400) == (0, 0, 0)


def test_trend_compares_medians_and_reads_direction() -> None:
    pts = [(TODAY - timedelta(days=d), 1.0) for d in range(50, 130, 10)]  # the 3 months before: 1.0
    pts += [(TODAY - timedelta(days=d), 1.1) for d in range(0, 40, 10)]  # the last 6 weeks: 1.1
    t = data.trend(pts, TODAY)
    assert t["verdict"] == "up" and round(t["change_pct"]) == 10 and t["n_recent"] == 4
    assert data.trend(pts, TODAY, higher_is_better=False)["verdict"] == "down"
    assert data.trend(pts[:2], TODAY)["verdict"] is None  # too few sessions: no verdict


def test_italian_number_formatting() -> None:
    assert insights.n_it(1234.5, 1) == "1 234,5"
    assert insights.n_it(-4.5, 1, True) == "−4,5" and insights.pct_it(3.2) == "+3%"
    assert insights.hms(5629) == "1:33:49" and insights.pace_km(315) == "5:15/km"


def _payload(**over: Any) -> dict[str, Any]:
    """A minimal payload: every block the insights read, empty or neutral."""
    flat = {"verdict": None, "recent": None, "previous": None, "n_recent": 0, "change_pct": None, "yoy_pct": None,
            "better_pct": None}
    comp = {"recent": None, "previous": None, "n_recent": 0, "n_previous": 0, "delta": None}
    vol = {"km_7": 0, "km_week_before": 0, "ramp_pct": None}
    d = {"today": TODAY.isoformat(), "target": None, "recent_race": False, "state": None, "event": None,
         "intensity": None, "hero": None,
         "run": {"efficiency": {"trend": flat}, "easy_pace": {"recent": None}, "bests": [], "dynamics": [],
                 "decoupling": comp, "volume": vol},
         "bike": {"efficiency_outdoor": {"trend": flat}, "efficiency_indoor": {"trend": flat}, "power": [],
                  "ftp": {}, "decoupling": comp},
         "swim": {"pace": {"trend": flat}, "swolf": comp},
         "health": {"metrics": [], "sleep": None, "alarm": None},
         "strength": {"sessions_28": 0, "sessions_90": 0, "last": None},
         "consistency": {"active_days": 10, "days": 28}, "patterns": {}, "years": {"years": []}}
    d.update(over)
    return d


def test_insights_name_the_numbers_and_rank_the_alarms_first() -> None:
    hero = {"ctl": 90.0, "ctl_28": 97.0, "ctl_365": 104.0, "acwr": 1.7, "monotony": 1.0, "form": 0.04, "tsb": 3.0,
            "rank": 0.76, "history_from": "2016-05-30", "readiness": {"score": 96}}
    d = _payload(hero=hero, recent_race=True)
    d["bike"]["ftp"] = {"set": 245, "estimate": 216, "from_w": 227, "date": "2026-09-10"}
    d["health"]["alarm"] = {"rhr_base": 40, "rhr": 47, "hrv": 60}
    out = insights.build(d)
    g = out["groups"]
    assert g["watch"][0]["title"].startswith("FC a riposo alta")  # the strongest signal leads
    assert any("ACWR" in i["title"] or "Picco" in i["title"] for i in g["watch"])
    ftp = next(i for i in g["focus"] if i["title"] == "Verifica l'FTP")
    assert "245 W" in ftp["text"] and "216 W" in ftp["text"]
    assert any(i["title"] == "Forma in calo" and "Dopo una gara" in i["text"] for i in g["down"])
    assert all(len(v) <= insights.MAX_PER_GROUP for v in g.values())
    assert out["summary"].startswith("Forma 90: più alta del 76% dei tuoi giorni dal 2016")
    assert "Da tenere d'occhio" in out["summary"]


def test_insights_without_data_still_answer() -> None:
    out = insights.build(_payload())
    assert all(v == [] for v in out["groups"].values()) and out["patterns"] == []
    assert "backfill" in out["summary"]


def test_event_gap_points_at_the_discipline_behind_past_seasons() -> None:
    same = {"ctl": 85.0, "h_bike": 5.0, "h_run": 1.3, "h_swim": 1.5, "run_km": 15.0}
    cur = {"ctl": 90.0, "h_bike": 2.0, "h_run": 2.1, "h_swim": 1.4, "run_km": 25.0}
    ev = {"event": "Test 70.3", "days": 160, "sport": "triathlon",
          "series": [{"label": "2025", "current": False, "same_point": same},
                     {"label": "2027", "current": True, "same_point": cur}]}
    g = insights.build(_payload(event=ev))["groups"]
    assert any("parti più avanti" in i["title"] for i in g["strong"])
    focus = next(i for i in g["focus"] if "margine" in i["title"])
    assert focus["area"] == "Bici" and "2,0 h" in focus["text"] and "52%" in focus["text"]


# -- against the fake account -----------------------------------------------------------------------------------------
def _page_data(html: str) -> dict[str, Any]:
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    assert m
    return json.loads(m.group(1))


def test_payload_and_page_from_the_fake_account(full, paths: Paths, settings: Settings,  # noqa: F811
                                               clock: FakeClock) -> None:
    full.execute("UPDATE activity SET name = ? WHERE activity_id = (SELECT MAX(activity_id) FROM activity)",
                 ("</script><img src=x onerror=alert(1)> & co",))
    d = build.payload(full, paths, settings, clock=clock)
    assert d["today"] == "2026-10-28" and d["hero"]["ctl"] > 0
    assert len(d["series"]["dates"]) == data.HISTORY_DAYS and d["series"]["dates"][-1] == "2026-10-28"
    assert len(d["weekly"]["weeks"]) == data.WEEKS
    assert set(d["insights"]["groups"]) == set(insights.GROUPS) and d["insights"]["summary"]
    assert d["target"]["name"] == "Test 70.3" and d["events"][0]["days"] == 11  # the A event, not the first one
    assert d["state"] is None and d["recent"]
    # CTL per sport adds up to the total CTL
    s = d["series"]
    total = sum(s[f"ctl_{k}"][-1] for k in data.KEYS)
    assert abs(total - s["ctl"][-1]) < 0.5

    path = build.build(full, paths, settings, clock=clock)
    assert path == build.page_path(paths) and path.parent == paths.home / "dashboard"
    html = path.read_text(encoding="utf-8")
    assert "</script><img" not in html  # untrusted text cannot close the data block
    assert _page_data(html)["recent"][0]["name"].startswith("</script>")
    assert "cdn" not in html and "http://" not in html.replace("http://www.w3.org/2000/svg", "")  # self-contained


def test_page_script_parses(full, paths: Paths, settings: Settings, clock: FakeClock,  # noqa: F811
                            tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    html = build.build(full, paths, settings, clock=clock).read_text(encoding="utf-8")
    script = html.split("<script>")[1].split("</script>")[0]
    (tmp_path / "page.js").write_text(script, encoding="utf-8")
    r = subprocess.run([node, "--check", str(tmp_path / "page.js")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_after_sync_only_updates_an_existing_page(full, paths: Paths, settings: Settings,  # noqa: F811
                                                  clock: FakeClock) -> None:
    page = build.page_path(paths)
    build.after_sync(full, paths, settings, clock)
    assert not page.exists()  # never created behind the owner's back
    build.build(full, paths, settings, clock=clock)
    page.write_text("old", encoding="utf-8")
    settings.dashboard.auto_update = False
    build.after_sync(full, paths, settings, clock)
    assert page.read_text(encoding="utf-8") == "old"
    settings.dashboard.auto_update = True
    build.after_sync(full, paths, settings, clock)
    assert page.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_coaching_state_reaches_the_page(full, paths: Paths, settings: Settings, clock: FakeClock) -> None:  # noqa: F811
    from test_context import write_state

    write_state(paths)
    d = build.payload(full, paths, settings, clock=clock)
    assert d["state"]["plan"]["days"][0]["session"].startswith("corsa facile")
    assert any(i["area"] == "Sintomi" for i in d["insights"]["groups"]["watch"])


def test_open_dashboard_tool(warmed, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    svc: CoachService = warmed[0]
    opened: list[Path] = []
    monkeypatch.setattr(build, "open_in_browser", lambda p: opened.append(p) or True)
    r = svc.open_dashboard(open_browser=False)
    assert "error" not in r, r
    assert Path(r["path"]).exists() and r["url"].startswith("file:") and r["opened"] is False and not opened
    assert r["summary"] and set(r["insights"]) == set(insights.GROUPS) and "freshness" in r
    assert svc.open_dashboard()["opened"] is True and opened


def test_inputs_without_events_or_history(paths: Paths, settings: Settings, conn, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    d = build.payload(conn, paths, settings, clock=clock)
    assert d["hero"] is None and d["event"] is None and d["target"] is None and d["recent"] == []
    assert d["body"] is None  # no weight anywhere: no card
    assert "backfill" in d["insights"]["summary"]
    html = build.render(d)
    assert _page_data(html)["hero"] is None and _page_data(html)["body"] is None
    assert load_inputs(paths).problems  # the page shows them


# -- weight and body composition (docs/PLAN-BODY.md §8) ---------------------------------------------------------------
BODY_KEYS = ["weight_kg", "fat_pct", "fat_mass_kg", "fat_free_mass_kg", "muscle_mass_kg", "w_per_kg"]


def _peso_items(d: dict[str, Any]) -> list[dict[str, Any]]:
    return [i for g in d["insights"]["groups"].values() for i in g if i["area"] == "Peso"]


def test_body_block_from_the_log(full, paths: Paths, settings: Settings, clock: FakeClock) -> None:  # noqa: F811
    rows = [r for r in _real_looking_log() if (r.date, r.time) != (TODAY - timedelta(days=3), "07:10")]
    rows.append(_row(TODAY - timedelta(days=3), 78.0, "07:10", fat_pct=15.6, muscle_mass_kg=55.2))  # somebody else
    _write_log(paths, rows)
    d = build.payload(full, paths, settings, clock=clock)
    b = d["body"]
    assert (b["source"], b["source_label"], b["ftp"], b["ftp_date"]) == ("body-log", "registro delle pesate", 245, None)
    assert b["summary"]["weigh_ins"] == 66 and "flags" not in b["summary"]
    assert "weight" not in d["health"]  # the card replaced the line that quoted athlete.yaml

    s = b["series"]
    assert {len(v) for v in s.values()} == {56} and (s["dates"][0], s["dates"][-1]) == ("2026-09-03", "2026-10-28")
    i = s["dates"].index("2026-10-25")
    assert s["weight"][i] == 78.0 and [k for k, x in enumerate(s["excluded"]) if x] == [i]
    assert s["trend"][i] == s["trend"][i - 1]  # an excluded reading does not move the trend
    assert s["trend"][-1] == b["summary"]["trend_kg"] and s["trend"][0] == s["weight"][0] == 71.5
    assert s["fat_pct_28"][:7] == [None] * 7 and s["fat_pct_28"][7] is not None  # eight morning values needed
    comp = b["summary"]["composition"]
    assert s["fat_pct_28"][-1] == comp["fat_pct"]["recent"] and s["muscle_kg_28"][-1] == 55.2

    t = b["table"]
    assert [(c["key"], c["date"]) for c in t["columns"]] == [
        ("now", "2026-10-28"), ("d28", "2026-09-30"), ("d90", "2026-07-30"), ("d365", "2025-10-28")]
    assert [r["key"] for r in t["rows"]] == BODY_KEYS
    assert all(r["label"] and r["unit"] and r["decimals"] in (1, 2) for r in t["rows"])
    by = {r["key"]: r["values"] for r in t["rows"]}
    assert by["weight_kg"][0] == b["summary"]["trend_kg"]
    assert by["weight_kg"][1] == s["trend"][s["dates"].index("2026-09-30")]
    assert by["weight_kg"][2:] == [None, None]  # the log is 56 days long
    assert by["fat_pct"] == [comp["fat_pct"]["recent"], comp["fat_pct"]["previous"], None, None]
    assert by["fat_mass_kg"][:2] == [comp["fat_mass_kg"]["recent"], comp["fat_mass_kg"]["previous"]]
    assert by["w_per_kg"][0] == b["summary"]["w_per_kg"] == round(245 / by["weight_kg"][0], 2)
    assert by["w_per_kg"][1] == round(245 / by["weight_kg"][1], 2) and by["w_per_kg"][2:] == [None, None]
    assert b["n"] == {"weight_28": 27, "weight_90": 55, "fat_recent": 27, "fat_previous": 28}
    assert _page_data(build.render(d))["body"]["series"]["dates"] == s["dates"]


def test_body_block_keeps_three_years_and_an_old_trend_is_not_a_value(paths: Paths, settings: Settings, conn,  # type: ignore[no-untyped-def]
                                                                      clock: FakeClock) -> None:
    old = [_row(TODAY - timedelta(days=d), 72.0) for d in (1500, 1200, 400, 380, 365, 100, 76)]
    _write_log(paths, old)
    b = build.payload(conn, paths, settings, clock=clock)["body"]
    assert b["series"]["dates"][0] == (TODAY - timedelta(days=400)).isoformat() and len(b["series"]["dates"]) == 5
    # now: the last accepted weigh-in is 76 days old; 28 days ago: 48 days; 90 days ago: 10 days; a year ago: that day
    assert [r["key"] for r in b["table"]["rows"]] == ["weight_kg"]  # no composition, no FTP: those rows are left out
    assert b["table"]["rows"][0]["values"] == [None, None, 72.0, 72.0]
    _write_log(paths, old[:2])  # nothing in the three years of the page, nothing near the four dates
    b = build.payload(conn, paths, settings, clock=clock)["body"]
    assert b["series"] is None and b["table"] is None and b["summary"]["trend_kg"] == 72.0


def test_body_block_from_garmin_weigh_ins(full, paths: Paths, settings: Settings, clock: FakeClock) -> None:  # noqa: F811
    d = build.payload(full, paths, settings, clock=clock)
    b = d["body"]
    assert (b["source"], b["source_label"]) == ("garmin", "Garmin") and b["summary"]["last"]["weight_kg"] == 72.4
    s = b["series"]
    assert len(s["dates"]) > 50 and all(date.fromisoformat(x).weekday() == 0 for x in s["dates"])  # the fake's Mondays
    assert set(s["weight"]) == {72.4} and not any(s["excluded"]) and set(s["fat_pct_28"]) == {None}  # 4 in 28 days
    by = {r["key"]: r["values"] for r in b["table"]["rows"]}
    assert set(by) == {"weight_kg", "w_per_kg"}  # weekly weigh-ins since 2025-11-03: nothing a year ago
    assert by["weight_kg"] == [72.4, 72.4, 72.4, None] and by["w_per_kg"] == [3.38, 3.38, 3.38, None]
    assert _peso_items(d) == []


def test_body_block_from_athlete_yaml_and_without_any_weight(paths: Paths, settings: Settings, conn,  # type: ignore[no-untyped-def]
                                                             clock: FakeClock) -> None:
    d = build.payload(conn, paths, settings, clock=clock)
    assert d["body"] is None and _page_data(build.render(d))["body"] is None
    (paths.config_dir / "athlete.yaml").write_text("weight_kg: 72\nweight_date: 2026-09-09\nftp: 245\n",
                                                   encoding="utf-8")
    d = build.payload(conn, paths, settings, clock=clock)
    assert d["body"] == {"source": "athlete.yaml", "source_label": "inserito a mano in athlete.yaml", "ftp": 245,
                         "ftp_date": None, "summary": {"last": {"date": "2026-09-09", "weight_kg": 72.0}},
                         "n": None, "series": None, "table": None}
    assert _peso_items(d) == [] and _page_data(build.render(d))["body"]["series"] is None


def _body(summary: dict[str, Any] | None = None, *, w_per_kg: tuple[float | None, ...] = (3.5, 3.48, 3.47, None),
          **over: Any) -> dict[str, Any]:
    """A body block as ``data.body_block`` gives it, quiet unless ``summary`` or ``over`` say otherwise."""
    cols = [{"key": k, "label": label, "date": (TODAY - timedelta(days=ago)).isoformat()}
            for k, label, ago in data.BODY_COLUMNS]
    kg = [None if w is None else round(245 / w, 2) for w in w_per_kg]
    b = {"source": "body-log", "source_label": "registro delle pesate", "ftp": 245, "ftp_date": None,
         "summary": {"weigh_ins": 60, "last": {"date": TODAY.isoformat(), "weight_kg": 70.0}, "days_since_last": 0,
                     "trend_kg": 70.0, "trend_date": TODAY.isoformat(), **(summary or {})},
         "n": {"weight_28": 20, "weight_90": 61, "fat_recent": 19, "fat_previous": 21},
         "series": {"dates": [TODAY.isoformat()], "weight": [70.0], "excluded": [False], "trend": [70.0],
                    "fat_pct_28": [None], "muscle_kg_28": [None]},
         "table": {"columns": cols, "rows": [
             {"key": "weight_kg", "label": "Peso (tendenza)", "unit": "kg", "decimals": 1, "values": kg},
             {"key": "w_per_kg", "label": "Watt per chilo", "unit": "W/kg", "decimals": 2, "values": list(w_per_kg)}]}}
    b.update(over)
    return b


def _peso(body: dict[str, Any] | None, **over: Any) -> dict[str, dict[str, Any]]:
    """The weight findings of a payload, by title."""
    groups = insights.build(_payload(body=body, **over))["groups"]
    return {i["title"]: i for g in groups.values() for i in g if i["area"] == "Peso"}


def test_weight_findings_quiet_payload_and_single_value() -> None:
    assert _peso(_body()) == {} and _peso(None) == {}
    alone = _body({"slope_kg_week": -1.4, "slope_pct_week": -2.0}, series=None, table=None, n=None,
                  source="athlete.yaml")
    assert _peso(alone) == {}  # the weight written in athlete.yaml: nothing to compare


def test_weight_finding_fast_loss() -> None:
    it = _peso(_body({"slope_kg_week": -0.56, "slope_pct_week": -0.8}))["Peso in calo veloce"]
    assert it["group"] == "watch" and it["ref"] == "body"
    assert "−0,56 kg a settimana" in it["text"] and "(−0,8% del peso), su 20 pesate" in it["text"]
    assert "Sopra lo 0,75% a settimana" in it["text"]
    it = _peso(_body({"slope_kg_week": -0.77, "slope_pct_week": -1.1}))["Peso in calo rapido"]
    assert "Oltre l'1% a settimana" in it["text"] and it["weight"] > 6
    assert _peso(_body({"slope_kg_week": -0.42, "slope_pct_week": -0.6})) == {}
    assert _peso(_body({"slope_kg_week": 0.5, "slope_pct_week": 0.7})) == {}  # a gain is a flag of the brief only


def test_weight_finding_lean_share_of_a_loss() -> None:
    it = _peso(_body({"change": {"weight_kg": -1.5, "fat_share": 0.55, "lean_share": 0.45}}))[
        "Nel calo di peso c'è massa magra"]
    assert it["group"] == "watch" and "scesa di 1,5 kg" in it["text"] and "il 45% è massa magra" in it["text"]
    assert "da confermare" in it["text"] and "Su 19 e 21 pesate del mattino" in it["text"]
    assert _peso(_body({"change": {"weight_kg": -1.5, "fat_share": 0.7, "lean_share": 0.3}})) == {}
    assert _peso(_body({"change": {"weight_kg": 1.5, "fat_share": 0.4, "lean_share": 0.6}})) == {}  # a gain


def test_weight_finding_old_weigh_in_only_near_the_target_event() -> None:
    old = {"trend_date": (TODAY - timedelta(days=12)).isoformat(), "days_since_last": 12,
           "last": {"date": (TODAY - timedelta(days=12)).isoformat(), "weight_kg": 70.0}}
    near = {"name": "Test Half", "days": 40, "phase": "picco", "sport": "running"}
    title = "Pesata vecchia a ridosso della gara"
    it = _peso(_body(old), target=near)[title]
    assert it["group"] == "watch" and "L'ultima pesata è di 12 giorni fa (16/10)" in it["text"]
    assert "mancano 40 giorni a Test Half" in it["text"] and "60 pesate" in it["text"]
    # the newest reading was excluded as an outlier: the age is the accepted one's, and the sentence says so
    assert "L'ultima pesata accettata è di 12 giorni fa" in _peso(_body({**old, "days_since_last": 0}),
                                                                 target=near)[title]["text"]
    assert _peso(_body(old), target={**near, "days": 70}) == {}  # ten weeks away
    assert _peso(_body(old)) == {}  # no target event
    assert _peso(_body(old, source="garmin", source_label="Garmin"), target=near) == {}  # nobody's log
    # a log whose weigh-ins are all older than the page's three years has no series and no table: still a finding
    assert title in _peso(_body(old, series=None, table=None), target=near)
    fresh = {"trend_date": (TODAY - timedelta(days=10)).isoformat(), "days_since_last": 10}
    assert _peso(_body(fresh), target=near) == {}


def test_weight_finding_watts_per_kilo_at_todays_ftp() -> None:
    up = (3.5, 3.47, 3.4, None)  # +2.9 % on 90 days ago
    title = "Più watt per chilo"
    it = _peso(_body(w_per_kg=up))[title]
    assert it["group"] == "strong" and "Con l'FTP di oggi (245 W) sei a 3,50 W/kg contro 3,40" in it["text"]
    assert "(+2,9%)" in it["text"] and "da 72,1 a 70,0 kg" in it["text"] and "Su 61 pesate in 90 giorni" in it["text"]
    since = (TODAY - timedelta(days=90)).isoformat()
    assert title in _peso(_body(w_per_kg=up, ftp_date=since))  # set on or before that day: unchanged since
    assert _peso(_body(w_per_kg=up, ftp_date=(TODAY - timedelta(days=89)).isoformat())) == {}  # changed inside
    assert _peso(_body(w_per_kg=(3.5, 3.47, 3.44, None))) == {}  # +1.7 %
    assert _peso(_body(w_per_kg=(3.5, 3.47, None, None))) == {}  # no weight 90 days ago
    assert _peso(_body(w_per_kg=up, ftp=None)) == {}
    # while the weight falls fast, the gain in W/kg is not presented as a strength
    assert set(_peso(_body({"slope_kg_week": -0.77, "slope_pct_week": -1.1}, w_per_kg=up))) == {"Peso in calo rapido"}
    # and a strength in weight is not "the strong point of the moment" of the summary
    hero = {"ctl": 90.0, "ctl_28": 90.0, "ctl_365": 90.0, "acwr": 1.0, "monotony": 1.0, "form": 0.0, "tsb": 0.0,
            "rank": 0.5, "history_from": "2016-05-30", "readiness": {"score": 80}}
    assert "punto forte" not in insights.build(_payload(body=_body(w_per_kg=up), hero=hero))["summary"]


def test_weight_finding_fat_down_with_lean_stable() -> None:
    def comp(fm: tuple[float, float], ffm: tuple[float, float]) -> dict[str, Any]:
        return {"composition": {"fat_mass_kg": {"recent": fm[0], "previous": fm[1]},
                                "fat_free_mass_kg": {"recent": ffm[0], "previous": ffm[1]}}}

    it = _peso(_body(comp((10.5, 11.1), (59.5, 59.3))))["Meno massa grassa, massa magra stabile"]
    assert it["group"] == "strong" and "10,5 kg" in it["text"] and "contro 11,1" in it["text"]
    assert "(−0,6 kg)" in it["text"] and "massa magra 59,5 kg (+0,2)" in it["text"]
    assert "su 19 e 21 pesate del mattino" in it["text"]
    assert _peso(_body(comp((10.5, 11.1), (59.5, 59.9)))) == {}  # the lean mass fell by 0.4 kg
    assert _peso(_body(comp((10.7, 11.1), (59.5, 59.5)))) == {}  # 0.4 kg of fat: under the threshold


def _pattern_ctx(n_days: int, time_: str = "07:00", source: str = "body-log", weigh_ins: int | None = None) -> data.Ctx:
    """Loads in a five-day cycle (100, 50, 50, rest, 50) and a weigh-in a day (the last ``weigh_ins`` days only):
    0.6 kg lighter the morning after a hard day, 0.3 kg heavier the morning after a rest day."""
    first = TODAY - timedelta(days=n_days - 1)
    metrics, rows = {}, []
    for i in range(n_days):
        day = first + timedelta(days=i)
        metrics[day.isoformat()] = {"date": day.isoformat(), "load": (100.0, 50.0, 50.0, 0.0, 50.0)[i % 5]}
        if weigh_ins is None or i >= n_days - weigh_ins:
            rows.append(_row(day, {1: 69.4, 4: 70.3}.get(i % 5, 70.0), time_))
    days = body_metrics.representative(rows)
    accepted, excluded = body_metrics.screen(days)
    weights = data.Weights(source=source, rows=rows, days=days, accepted=accepted, excluded=excluded,
                           settings=BodySettings())
    return data.Ctx(today=TODAY, inputs=Inputs(), acts=[], fit={}, daily={}, sleep={}, hrv={}, metrics=metrics,
                    zones=[], max_hr=None, lthr={}, weights=weights)


def test_pattern_weight_after_a_hard_day() -> None:
    p = data.patterns(_pattern_ctx(120))["weight_after_load"]
    assert p["hard_from"] == 100 and p["n_hard"] >= 20 and p["n_rest"] >= 20
    assert p["hard_1"] == pytest.approx(-0.6, abs=0.02)  # 69.4 against a week averaging 70.0
    assert p["rest_1"] == pytest.approx(0.34, abs=0.02)  # 70.3 against a week averaging 69.96
    item = insights.patterns(_payload(patterns={"weight_after_load": p}))[0]
    assert item["ref"] == "body" and f"sopra 100 pesi in media {insights.n_it(-p['hard_1'], 2)} kg in meno" in item["text"]
    assert f"Su {p['n_hard']} giorni duri e {p['n_rest']} di riposo" in item["text"]
    # too few training days for a "hardest 20 %", evening weigh-ins, a hand-written weight, no weight at all
    assert "weight_after_load" not in data.patterns(_pattern_ctx(45))
    assert "weight_after_load" not in data.patterns(_pattern_ctx(120, time_="19:00"))
    assert "weight_after_load" not in data.patterns(_pattern_ctx(120, source="athlete.yaml"))
    none = _pattern_ctx(120)
    none.weights = None
    assert "weight_after_load" not in data.patterns(none)
    # the loads of 120 days but the weigh-ins of the last 38: 7 hard days with a week before and a morning after
    assert "weight_after_load" not in data.patterns(_pattern_ctx(120, weigh_ins=38))
    assert data.patterns(_pattern_ctx(120, weigh_ins=48))["weight_after_load"]["n_hard"] >= 8


# -- the weight card: what the independent review of phase 7.4 found ---------------------------------------------------
def test_pattern_does_not_take_days_before_garmins_history_for_rest_days() -> None:
    whole = data.patterns(_pattern_ctx(200))["weight_after_load"]
    ctx = _pattern_ctx(200)  # the same weigh-ins, but the loads of the last 120 days only
    for i in range(80):
        del ctx.metrics[(TODAY - timedelta(days=199 - i)).isoformat()]
    p = data.patterns(ctx)["weight_after_load"]
    assert p["n_rest"] <= 120 // 5 < whole["n_rest"]  # one rest day in five, in the days that have a load at all
    assert p["rest_1"] == pytest.approx(0.34, abs=0.02)  # and the 80 days without one did not dilute the mean


def test_pattern_sentence_says_what_the_numbers_say() -> None:
    def text(hard: float, rest: float) -> str:
        p = {"hard_from": 100, "n_hard": 20, "n_rest": 21, "hard_1": hard, "rest_1": rest}
        return str(insights.patterns(_payload(patterns={"weight_after_load": p}))[0]["text"])

    t = text(-0.6, 0.34)
    assert "pesi in media 0,60 kg in meno rispetto alle mattine della settimana prima" in t
    assert "dopo un giorno di riposo, 0,34 kg in più." in t and "liquidi e glicogeno" in t
    t = text(-0.0, 0.004)  # no difference: no explanation of one, and no "−0,00"
    assert "pesi in media quanto nelle mattine della settimana prima;" in t and "riposo, lo stesso." in t and "0,00" not in t
    assert "non c'è una differenza apprezzabile" in t and "liquidi" not in t
    assert "liquidi" not in text(0.25, 0.1) and "liquidi" in text(0.3, 0.1)  # the threshold is 0.2 kg between the two


def test_table_trend_is_empty_exactly_when_the_weigh_in_is_called_old(paths: Paths, settings: Settings, conn,  # type: ignore[no-untyped-def]
                                                                      clock: FakeClock) -> None:
    """The W/kg strength reads the table's "now" and the "old weigh-in" item fires past OLD_WEIGH_IN_DAYS: with one
    limit for both, the page cannot praise a number it calls out of date."""
    assert data.BODY_TREND_MAX_AGE_DAYS == body_metrics.OLD_WEIGH_IN_DAYS == 10
    (paths.config_dir / "athlete.yaml").write_text("ftp: 245\n", encoding="utf-8")
    _write_log(paths, [_row(TODAY - timedelta(days=d), 72.0) for d in (10, 12, 14)])
    b = build.payload(conn, paths, settings, clock=clock)["body"]
    by = {r["key"]: r["values"] for r in b["table"]["rows"]}
    assert by["weight_kg"][0] == 72.0 and by["w_per_kg"][0] == 3.4
    _write_log(paths, [_row(TODAY - timedelta(days=d), 72.0) for d in (11, 13, 15)])
    b = build.payload(conn, paths, settings, clock=clock)["body"]
    assert b["table"] is None and b["summary"]["trend_kg"] == 72.0 and b["summary"]["w_per_kg"] == 3.4


def test_weight_findings_do_not_praise_a_loss_the_page_warns_about() -> None:
    up = (3.5, 3.47, 3.4, None)
    fat_down = {"composition": {"fat_mass_kg": {"recent": 10.5, "previous": 11.1},
                                "fat_free_mass_kg": {"recent": 59.5, "previous": 59.3}}}
    assert set(_peso(_body(fat_down, w_per_kg=up))) == {"Più watt per chilo", "Meno massa grassa, massa magra stabile"}
    fast = {"slope_kg_week": -0.77, "slope_pct_week": -1.1}
    assert set(_peso(_body({**fat_down, **fast}, w_per_kg=up))) == {"Peso in calo rapido"}
    lean = {"change": {"weight_kg": -1.5, "fat_share": 0.55, "lean_share": 0.45}}
    assert set(_peso(_body(lean, w_per_kg=up))) == {"Nel calo di peso c'è massa magra"}


def test_weight_finding_thresholds_at_their_edges_and_the_numbers_shown() -> None:
    def comp(fm: tuple[float, float], ffm: tuple[float, float]) -> dict[str, Any]:
        return {"composition": {"fat_mass_kg": {"recent": fm[0], "previous": fm[1]},
                                "fat_free_mass_kg": {"recent": ffm[0], "previous": ffm[1]}}}

    title = "Meno massa grassa, massa magra stabile"
    assert title in _peso(_body(comp((10.6, 11.1), (59.5, 59.2))))  # exactly −0.5 kg of fat and +0.3 kg of lean
    assert _peso(_body(comp((10.7, 11.1), (59.5, 59.2)))) == {}  # −0.4
    assert _peso(_body(comp((10.6, 11.1), (59.5, 59.1)))) == {}  # +0.4
    assert _peso(_body(comp((10.6, 11.1), (59.1, 59.5)))) == {}  # −0.4
    # the rule reads the one-decimal numbers it shows: 15.04 and 15.56 are 15,0 and 15,6, and the difference is theirs
    t = _peso(_body(comp((15.04, 15.56), (59.5, 59.5))))[title]["text"]
    assert "15,0 kg" in t and "contro 15,6" in t and "(−0,6 kg)" in t and "(0,0)" in t
    # 8.75 and 9.25 read "8,8 contro 9,3", rounded half up as the page rounds them: half a kilo, and the sentence says
    # so; 8.85 and 9.25 read "8,9 contro 9,3": under the threshold
    t = _peso(_body(comp((8.75, 9.25), (59.5, 59.5))))[title]["text"]
    assert "8,8 kg" in t and "contro 9,3" in t and "(−0,5 kg)" in t
    assert _peso(_body(comp((8.85, 9.25), (59.5, 59.5)))) == {}
    t = _peso(_body(comp((15.04, 15.56), (59.46, 59.54))))[title]["text"]  # −0.08: 59,5 against 59,5
    assert "massa magra 59,5 kg (0,0)" in t and "−0,0)" not in t


def test_weight_finding_lean_share_above_the_whole_loss() -> None:
    """Weight down with the fat mass up: no share (it would be above 100 %), the two changes in kilos."""
    fat_up = {"weight_kg": -1.2, "fat_kg": 0.35, "lean_kg": -1.55}
    it = _peso(_body({"change": fat_up}))["Nel calo di peso c'è massa magra"]
    assert ("La media di 28 giorni delle pesate del mattino è scesa di 1,2 kg rispetto ai 28 prima: secondo la "
            "bilancia massa magra −1,6 kg e massa grassa +0,4 kg, quindi il calo è tutto di massa magra (da "
            "confermare: la bioimpedenza risente dell'idratazione). Su 19 e 21 pesate del mattino.") == it["text"]
    flags = body_metrics.flags({"change": fat_up}, [], TODAY)
    assert flags == ["Calo di peso di 1.2 kg in 28 giorni (pesate del mattino): massa magra -1.6 kg, massa grassa "
                     "+0.4 kg secondo la bilancia, quindi tutto di massa magra (da confermare: la bioimpedenza "
                     "risente dell'idratazione)"]
    flags = body_metrics.flags({"change": {"weight_kg": -1.5, "fat_kg": -0.83, "lean_kg": -0.67, "fat_share": 0.55,
                                           "lean_share": 0.45}}, [], TODAY)
    assert flags == ["Calo di peso di 1.5 kg in 28 giorni (pesate del mattino), 45% massa magra secondo la bilancia "
                     "(da confermare: la bioimpedenza risente dell'idratazione)"]
    # weight down, fat down by more, lean up: nothing to warn about, and no share either
    fat_down = {"weight_kg": -1.2, "fat_kg": -1.9, "lean_kg": 0.7}
    assert _peso(_body({"change": fat_down})) == {} and body_metrics.flags({"change": fat_down}, [], TODAY) == []


def test_a_lean_warning_and_a_fat_loss_strength_never_together() -> None:
    """The page could say both "Nel calo di peso c'è massa magra" and "Meno massa grassa, massa magra stabile"."""
    both = {"change": {"weight_kg": -1.5, "fat_kg": -0.83, "lean_kg": -0.67, "fat_share": 0.55, "lean_share": 0.45},
            "composition": {"fat_mass_kg": {"recent": 10.5, "previous": 11.1},
                            "fat_free_mass_kg": {"recent": 59.5, "previous": 59.3}}}
    assert set(_peso(_body(both))) == {"Nel calo di peso c'è massa magra"}


def test_weight_finding_old_weigh_in_on_race_day_and_without_a_card() -> None:
    old = {"trend_date": (TODAY - timedelta(days=12)).isoformat(), "days_since_last": 12}
    near = {"name": "Test Half", "days": 40, "phase": "picco", "sport": "running"}
    title = "Pesata vecchia a ridosso della gara"
    assert "e Test Half è oggi:" in _peso(_body(old), target={**near, "days": 0})[title]["text"]
    assert "e manca 1 giorno a Test Half:" in _peso(_body(old), target={**near, "days": 1})[title]["text"]
    assert "e mancano 2 giorni a Test Half:" in _peso(_body(old), target={**near, "days": 2})[title]["text"]
    assert _peso(_body(old), target=near)[title]["ref"] == "body"
    # every weigh-in older than the page's three years: the finding stands, but there is no card to link to
    assert _peso(_body(old, series=None, table=None), target=near)[title]["ref"] is None


def test_body_settings_reach_the_dashboard(paths: Paths, settings: Settings, conn, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    _write_log(paths, [_row(TODAY - timedelta(days=i), 72.0, "13:00", fat_pct=14.0) for i in range(20)])
    s = build.payload(conn, paths, settings, clock=clock)["body"]["series"]
    assert set(s["fat_pct_28"]) == {None}  # 13:00 is not a morning weigh-in
    settings.body.morning_window = ["03:00", "14:00"]
    s = build.payload(conn, paths, settings, clock=clock)["body"]["series"]
    assert s["fat_pct_28"][-1] == 14.0
    _write_log(paths, [_row(TODAY - timedelta(days=i), 72.0 if i else 73.5) for i in range(20)])  # +2.1 % today
    assert not any(build.payload(conn, paths, settings, clock=clock)["body"]["series"]["excluded"])
    settings.body.outlier_pct = 2.0
    assert build.payload(conn, paths, settings, clock=clock)["body"]["series"]["excluded"][-1] is True


def test_body_block_with_weigh_ins_without_a_time(paths: Paths, settings: Settings, conn, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    _write_log(paths, [_row(TODAY - timedelta(days=i), 72.0 + i / 100, None, fat_pct=14.0) for i in range(30)])
    b = build.payload(conn, paths, settings, clock=clock)["body"]
    s = b["series"]
    assert len(s["dates"]) == 30 and s["weight"][-1] == 72.0 and b["summary"]["trend_kg"] is not None
    assert set(s["fat_pct_28"]) == {None}  # composition needs morning weigh-ins: a dictated one has no time
    assert [r["key"] for r in b["table"]["rows"]] == ["weight_kg"]


def _run_page(html: str, tmp_path: Path) -> dict[str, Any]:
    """Run the page's script on a minimal DOM (tests/dom_stub.js) and return what it built."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    page = tmp_path / "page.html"
    page.write_text(html, encoding="utf-8")
    r = subprocess.run([node, str(Path(__file__).with_name("dom_stub.js")), str(page)], capture_output=True,
                       text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr
    out: dict[str, Any] = json.loads(r.stdout)
    assert out["error"] is None, out["error"]
    if out["decimal"] != "1,5":  # a Node built without the Italian locale data prints 1.5: the texts cannot be compared
        pytest.skip("node without full ICU")
    return out


def test_page_runs_and_draws_the_weight_card(full, paths: Paths, settings: Settings, clock: FakeClock,  # noqa: F811
                                             tmp_path: Path) -> None:
    out = _run_page(build.render(build.payload(full, paths, settings, clock=clock)), tmp_path)  # Garmin's weigh-ins
    assert {"punto", "load", "health", "sleep", "body", "plan", "recent"} <= set(out["ids"]) and out["charts"] >= 12
    assert "Fonte: Garmin" in out["body"] and out["body"].count("Watt per chilo") == 2  # the tile and the table's row

    rows = [r for r in _real_looking_log() if (r.date, r.time) != (TODAY - timedelta(days=3), "07:10")]
    rows.append(_row(TODAY - timedelta(days=3), 78.0, "07:10", fat_pct=15.6, muscle_mass_kg=55.2))  # somebody else
    _write_log(paths, rows)
    out = _run_page(build.render(build.payload(full, paths, settings, clock=clock)), tmp_path)
    assert "Fonte: registro delle pesate · 66 pesate." in out["body"] and "Esclusa dalle medie" in out["body"]
    assert "Grasso corporeo" in out["body"] and "Massa muscolare" in out["body"] and "Confronto nel tempo" in out["body"]
    assert "78,0 kg" in out["body"] and "esclusa" in out["body"]  # the table view and the line about the reading
    # the excluded 78 kg does not stretch the axis over the athlete's own 69.9-71.5 kg: it sits on the plot's edge
    ticks = [float(t.replace(",", ".")) for t in out["bodyTicks"]]
    assert 69 <= min(ticks) and max(ticks) <= 73
    top, bottom = out["bodyPlot"]
    assert min(out["bodyPoints"]) == top and max(out["bodyPoints"]) <= bottom

    # the last weigh-in 12 days ago: the tile does not show as today's a W/kg the table leaves empty
    _write_log(paths, [_row(TODAY - timedelta(days=d), 72.0) for d in range(12, 60)])
    d = build.payload(full, paths, settings, clock=clock)
    assert d["body"]["summary"]["w_per_kg"] is not None
    out = _run_page(build.render(d), tmp_path)
    assert "Tendenza" in out["body"] and out["body"].count("Watt per chilo") == 1  # the table's row, for the past dates

    # a flat weight: a slope of −0.01 % a week is shown as "0,0%", not "−0,0%"
    _write_log(paths, [_row(TODAY - timedelta(days=d), 72.0 + d * 0.001) for d in range(30)])
    d = build.payload(full, paths, settings, clock=clock)
    assert d["body"]["summary"]["slope_pct_week"] == -0.01
    out = _run_page(build.render(d), tmp_path)
    assert "−0,01 kg" in out["body"] and " 0,0% del peso" in out["body"] and "−0,0%" not in out["body"]


def test_page_runs_without_a_weight_card(paths: Paths, settings: Settings, conn, clock: FakeClock,  # type: ignore[no-untyped-def]
                                         tmp_path: Path) -> None:
    d = build.payload(conn, paths, settings, clock=clock)
    out = _run_page(build.render(d), tmp_path)  # an empty cache, no weight anywhere
    assert "body" not in out["ids"] and "Peso:" not in out["text"] and "recent" in out["ids"]
    del d["body"]  # a payload written before the card existed
    assert "body" not in _run_page(build.render(d), tmp_path)["ids"]
    (paths.config_dir / "athlete.yaml").write_text("weight_kg: 72\nweight_date: 2026-09-09\n", encoding="utf-8")
    out = _run_page(build.render(build.payload(conn, paths, settings, clock=clock)), tmp_path)
    assert "body" not in out["ids"] and "Peso: 72,0 kg (9 set 2026, inserito a mano in athlete.yaml)." in out["text"]
    _write_log(paths, [_row(TODAY - timedelta(days=1500), 71.0)])  # a log, but nothing in the page's three years
    out = _run_page(build.render(build.payload(conn, paths, settings, clock=clock)), tmp_path)
    assert "body" not in out["ids"] and "Nessuna pesata negli ultimi tre anni." in out["text"]


# -- notes on weigh-ins (docs/PLAN-BODY.md, phase 7.4b) ---------------------------------------------------------------
HOSTILE_NOTE = "</script><b>x & co"


def _noted_log() -> list[Any]:
    """Twenty mornings at 72 kg: a note today, one two days ago, a hostile one five days ago, and an evening reading
    today whose note is not the day's (the morning weigh-in represents the day)."""
    notes = {0: "vestito, dopo colazione", 2: "pizza ieri sera", 5: HOSTILE_NOTE}
    rows = [_row(TODAY - timedelta(days=i), 72.0, "07:00", **({"note": notes[i]} if i in notes else {}))
            for i in range(20)]
    return [*rows, _row(TODAY, 72.9, "21:00", note="dopo cena")]


def test_body_series_carries_the_note_of_each_days_representative_weigh_in(paths: Paths, settings: Settings, conn,  # type: ignore[no-untyped-def]
                                                                          clock: FakeClock) -> None:
    _write_log(paths, _noted_log())
    d = build.payload(conn, paths, settings, clock=clock)
    s = d["body"]["series"]
    assert {len(v) for v in s.values()} == {20}
    assert s["note"][-1] == "vestito, dopo colazione" and s["note"][-3] == "pizza ieri sera"  # not "dopo cena"
    assert s["note"][-6] == HOSTILE_NOTE and [n for n in s["note"] if n] == [HOSTILE_NOTE, "pizza ieri sera",
                                                                             "vestito, dopo colazione"]
    assert d["body"]["summary"]["last"]["note"] == "dopo cena"  # the newest weigh-in as recorded is the evening one
    html = build.render(d)
    assert HOSTILE_NOTE not in html and "</script><b>" not in html  # free text cannot close the data block
    assert _page_data(html)["body"]["series"]["note"][-6] == HOSTILE_NOTE


def test_page_shows_the_notes_of_the_weigh_ins(full, paths: Paths, settings: Settings, clock: FakeClock,  # noqa: F811
                                               tmp_path: Path) -> None:
    d = build.payload(full, paths, settings, clock=clock)  # Garmin's weigh-ins: no note anywhere
    d["body"]["summary"].pop("unexplained", None)
    out = _run_page(build.render(d), tmp_path)
    assert "Nota" not in out["body"] and "Con nota" not in out["body"] and "non ha una nota" not in out["body"]
    assert out["bodyMarks"] == 0
    assert out["bodyTips"][0]["text"] and "72,4 kg" in out["bodyTips"][0]["text"] and out["bodyTips"][0]["note"] is None

    _write_log(paths, _noted_log())
    d = build.payload(full, paths, settings, clock=clock)
    d["body"]["summary"].pop("unexplained", None)
    out = _run_page(build.render(d), tmp_path)
    # the newest weigh-in, as the tile beside it, with its time: it need not be the morning one the chart shows
    assert re.search(r"Nota dell'ultima pesata \(\d\d:\d\d\): «dopo cena»", out["body"])
    assert "Con nota" in out["body"]  # the legend names the mark on the noted days
    # the table view: a column with each day's note, as text (the hostile one too)
    assert "Nota" in out["body"] and "pizza ieri sera" in out["body"] and HOSTILE_NOTE in out["body"]
    # the tooltip, as the keyboard walks back from today: the note of that day, or no note row at all
    tips = out["bodyTips"]
    assert [t["note"] for t in tips] == ["Nota: vestito, dopo colazione", None, "Nota: pizza ieri sera", None, None]
    assert all("72,0 kg" in t["text"] for t in tips) and "pizza ieri sera" in tips[2]["text"]
    assert "pizza" not in tips[1]["text"] and "Con nota" not in tips[0]["text"]  # the mark is not a value
    # a chart that passes no note keeps its tooltip as it was
    assert out["otherTips"] and out["otherTips"][0]["text"] and out["otherTips"][0]["note"] is None
    # the mark: a dark core on the three noted days, on top of their points
    assert out["bodyMarks"] == 3

    # this morning's weigh-in well off the last mornings and without a note: one line on the card, from the object
    # the packs' summary really produces
    _write_log(paths, [*[_row(TODAY - timedelta(days=i), 72.0) for i in range(1, 6)], _row(TODAY, 72.9, "07:05")])
    d = build.payload(full, paths, settings, clock=clock)
    assert d["body"]["summary"]["unexplained"] == {"date": TODAY.isoformat(), "time": "07:05", "weight_kg": 72.9,
                                                   "ref_kg": 72.0, "delta_kg": 0.9, "pct": 1.2}
    out = _run_page(build.render(d), tmp_path)
    assert ("La pesata di stamattina (07:05) è 0,90 kg sopra le ultime pesate del mattino (+1,2%, mediana 72,00 kg) e "
            "non ha una nota.") in out["body"] and "dillo al coach" in out["body"]
    _write_log(paths, [*[_row(TODAY - timedelta(days=i), 72.0) for i in range(1, 6)], _row(TODAY, 71.1, "07:05")])
    out = _run_page(build.render(build.payload(full, paths, settings, clock=clock)), tmp_path)
    assert "0,90 kg sotto le ultime pesate del mattino (−1,2%, mediana 72,00 kg)" in out["body"]


# -- the independent review of the body log ---------------------------------------------------------------------------
def test_italian_numbers_round_half_up_like_the_page() -> None:
    """n_it shares the packs' rule (fmt.half_up) and the page's nf: 70.05 is 70,1 everywhere, not 70,0."""
    assert [insights.n_it(v, 1) for v in (70.05, 70.25, -1.45)] == ["70,1", "70,3", "−1,5"]
    assert insights.n_it(1.45, 1, True) == "+1,5" and insights.n_it(-0.04, 1, True) == "0,0"
    assert insights.n_it(0.0, 0, True) == "0" and insights.pct_it(-0.4) == "0%"


def test_weight_sentence_shows_a_tie_as_the_card_does() -> None:
    up = (3.5, 3.47, 3.4, None)
    tab = _body(w_per_kg=up)["table"]
    tab["rows"][0]["values"] = [70.05, 70.6, 72.25, None]
    it = _peso(_body(w_per_kg=up, table=tab))["Più watt per chilo"]
    assert "la tendenza del peso è passata da 72,3 a 70,1 kg" in it["text"]


@pytest.mark.parametrize(("now", "raised"), [(3.57, True), (3.56, False), (4.08, True), (4.07, False)])
def test_weight_finding_watts_per_kilo_at_its_threshold(now: float, raised: bool) -> None:
    then = 3.5 if now < 4 else 4.0  # +2.0 % (W_PER_KG_GAIN_PCT) or +1.7 % / +1.75 %
    assert ("Più watt per chilo" in _peso(_body(w_per_kg=(now, now, then, None)))) is raised


@pytest.mark.parametrize(("days", "raised"), [(56, True), (57, False)])
def test_weight_finding_old_weigh_in_at_its_event_edge(days: int, raised: bool) -> None:
    old = {"trend_date": (TODAY - timedelta(days=12)).isoformat(), "days_since_last": 12}
    target = {"name": "Test Half", "days": days, "phase": "picco", "sport": "running"}
    assert ("Pesata vecchia a ridosso della gara" in _peso(_body(old), target=target)) is raised


@pytest.mark.parametrize(("kg", "shown"), [(70.05, "70,1"), (70.25, "70,3")])
def test_card_shows_a_tie_as_the_brief_and_the_sentences(kg: float, shown: str, paths: Paths, settings: Settings,  # type: ignore[no-untyped-def]
                                                         conn, clock: FakeClock, tmp_path: Path) -> None:
    _write_log(paths, [_row(TODAY - timedelta(days=i), kg) for i in range(3)])
    d = build.payload(conn, paths, settings, clock=clock)
    s = d["body"]["summary"]
    assert s["trend_kg"] == s["mean7_kg"] == kg and insights.n_it(kg, 1) == shown
    s["slope_kg_week"], s["slope_pct_week"] = -0.05, 1.45  # sgn rounds as nf: "+1,5", not toFixed's "+1,4"
    out = _run_page(build.render(d), tmp_path)
    assert f"Tendenza {shown} kg" in out["body"] and f"Media 7 giorni {shown} kg" in out["body"]
    assert "+1,5% del peso" in out["body"] and "−0,05 kg" in out["body"]
    s["slope_pct_week"] = -1.45
    assert "−1,5% del peso" in _run_page(build.render(d), tmp_path)["body"]


def test_card_counts_one_weigh_in_in_the_singular(paths: Paths, settings: Settings, conn, clock: FakeClock,  # type: ignore[no-untyped-def]
                                                  tmp_path: Path) -> None:
    _write_log(paths, [_row(TODAY, 70.0)])
    out = _run_page(build.render(build.payload(conn, paths, settings, clock=clock)), tmp_path)
    assert "Fonte: registro delle pesate · 1 pesata. Tendenza e medie usano una pesata al giorno: la prima del " \
           "mattino, se c'è." in out["body"]
    _write_log(paths, [_row(TODAY, 70.0), _row(TODAY, 70.4, "19:00")])
    out = _run_page(build.render(build.payload(conn, paths, settings, clock=clock)), tmp_path)
    assert "· 2 pesate." in out["body"]
