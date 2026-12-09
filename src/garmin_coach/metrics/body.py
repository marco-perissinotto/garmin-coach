"""Weight and body-composition metrics (formulas in docs/METRICS.md, docs/BODY.md). Heuristics, not medical
measures. Pure functions over the rows of one source (the body log, else Garmin's weigh-ins): no I/O."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from ..body import BodyRow
from ..context.fmt import dec, half_up

MORNING_WINDOW = ("03:00", "12:00")  # settings.body.morning_window overrides it
OUTLIER_PCT = 3.0  # settings.body.outlier_pct overrides it
OUTLIER_REF_N = 7  # the reference is the median of the previous 7 representative weights ...
OUTLIER_REF_DAYS = 14  # ... of the last 14 days, ...
OUTLIER_MIN_REF = 3  # ... and there is no guard with fewer than 3 of them
TREND_TAU_DAYS = 7.0
MEAN7_MIN, MEAN28_MIN = 3, 8  # accepted values needed for the 7- and 28-day means
SLOPE_DAYS, SLOPE_MIN_N, SLOPE_MIN_SPAN_DAYS = 28, 8, 14
COMP_DAYS, COMP_MIN_N = 28, 8  # composition: two 28-day windows, at least 8 morning values in each
SHARE_MIN_CHANGE_KG = 1.0  # fat + fat-free mass (28-day means, morning weigh-ins) must move this much: ``change``
OLD_WEIGH_IN_DAYS = 10
FAST_LOSS_PCT_WEEK = -0.75
FAST_LOSS_STRONG_PCT_WEEK = -1.0
GAIN_PCT_WEEK = 0.5
FLUID_SWING_PCT = 1.5
LEAN_SHARE_FLAG = 0.40
EXCLUDED_DAYS = 14
# This morning's weigh-in, without a note, this far (% of body weight) from the median of the last 3 morning weigh-ins
# of the 7 days before it (at least 2), is reported as `unexplained`: the coach asks what was different and records
# it as the weigh-in's note. Only for the athlete's own log (D-101).
NOTE_ASK_PCT = 1.2
NOTE_REF_DAYS, NOTE_REF_N, NOTE_REF_MIN = 7, 3, 2
NOTE_USUAL_DAYS, NOTE_USUAL_MIN, NOTE_USUAL_SD = 28, 8, 2.0  # ... and from what is usual for this athlete
COMPOSITION = ("fat_pct", "fat_mass_kg", "fat_free_mass_kg", "muscle_mass_kg", "water_pct")


@dataclass(frozen=True)
class DayWeight:
    """The representative weigh-in of one day."""

    date: date
    row: BodyRow
    morning: bool

    @property
    def kg(self) -> float:
        return self.row.weight_kg


def _seconds(hhmm: str) -> int:
    """Seconds since midnight of ``HH:MM`` or ``HH:MM:SS`` (the log keeps the seconds when its source has them)."""
    h, m, *s = hhmm.split(":")
    return int(h) * 3600 + int(m) * 60 + (int(s[0]) if s else 0)


def representative(rows: Iterable[BodyRow], window: Sequence[str] = MORNING_WINDOW) -> list[DayWeight]:
    """One weigh-in per day, oldest first: the earliest inside the morning window (``morning``; both ends included,
    to the second: 12:00:30 is past 12:00), else the earliest with a time, else the one without a time."""
    lo, hi = _seconds(window[0]), _seconds(window[1])
    by_day: dict[date, list[BodyRow]] = defaultdict(list)
    for r in rows:
        by_day[r.date].append(r)
    out = []
    for d in sorted(by_day):
        timed = sorted((r for r in by_day[d] if r.time), key=lambda r: _seconds(r.time or "0:0"))
        morning = [r for r in timed if lo <= _seconds(r.time or "0:0") <= hi]
        if morning:
            out.append(DayWeight(d, morning[0], True))
        else:
            out.append(DayWeight(d, timed[0] if timed else by_day[d][0], False))
    return out


def screen(days: Sequence[DayWeight], outlier_pct: float = OUTLIER_PCT) -> tuple[list[DayWeight], list[DayWeight]]:
    """(accepted, excluded). A day is excluded when its weight is more than ``outlier_pct`` away from the median of
    the previous 7 representative weights of the last 14 days (at least 3 of them, else no guard). The reference
    includes excluded days: one wrong reading cannot move a median of 7, and a real change (a holiday, a cut) is
    accepted again after a few weigh-ins instead of being excluded for good (D-098)."""
    accepted: list[DayWeight] = []
    excluded: list[DayWeight] = []
    for i, d in enumerate(days):
        ref = [x.kg for x in days[max(0, i - OUTLIER_REF_N):i] if (d.date - x.date).days <= OUTLIER_REF_DAYS]
        if len(ref) >= OUTLIER_MIN_REF:
            med = statistics.median(ref)
            if abs(d.kg - med) / med * 100 > outlier_pct + 1e-9:
                excluded.append(d)
                continue
        accepted.append(d)
    return accepted, excluded


def trend_series(days: Sequence[DayWeight], tau: float = TREND_TAU_DAYS) -> list[float]:
    """Gap-aware exponential smoothing: trend += (w − trend) × (1 − e^(−Δdays/τ)), started at the first weight.
    The (unrounded) trend after each day of ``days``, for the dashboard's line."""
    out: list[float] = []
    prev: date | None = None
    for d in days:
        if prev is None:
            t = d.kg
        else:
            t = out[-1] + (d.kg - out[-1]) * (1 - math.exp(-(d.date - prev).days / tau))
        out.append(t)
        prev = d.date
    return out


def trend(days: Sequence[DayWeight], tau: float = TREND_TAU_DAYS) -> float | None:
    """The trend after the last day (``trend_series``)."""
    series = trend_series(days, tau)
    return round(series[-1], 2) if series else None


def _window(days: Sequence[DayWeight], end: date, n_days: int, offset: int = 0) -> list[DayWeight]:
    """The days in (end − offset − n_days, end − offset]."""
    hi = end - timedelta(days=offset)
    lo = hi - timedelta(days=n_days)
    return [d for d in days if lo < d.date <= hi]


def _mean(values: Sequence[float], min_n: int, nd: int = 2) -> float | None:
    return round(statistics.fmean(values), nd) if len(values) >= min_n else None


def slope(days: Sequence[DayWeight], end: date) -> tuple[float, float] | None:
    """Least-squares line over the accepted weights of the last 28 days (at least 8 values over at least 14 days):
    (kg per week, % of body weight per week)."""
    sel = _window(days, end, SLOPE_DAYS)
    if len(sel) < SLOPE_MIN_N or (sel[-1].date - sel[0].date).days < SLOPE_MIN_SPAN_DAYS:
        return None
    xs = [(d.date - sel[0].date).days for d in sel]
    ys = [d.kg for d in sel]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sum((x - mx) ** 2 for x in xs)
    return round(b * 7, 2), round(b * 7 / my * 100, 2)


def _measure(row: BodyRow, name: str) -> float | None:
    if name == "fat_pct":
        return row.fat_ratio
    if name == "fat_mass_kg":
        return row.fat_mass
    if name == "fat_free_mass_kg":
        return row.fat_free_mass_kg
    v = getattr(row, name)
    return None if v is None else float(v)


def measure_means(days: Sequence[DayWeight], at: Sequence[date], name: str) -> list[float | None]:
    """For each day of ``at`` (ascending), the mean of one composition measure over the morning weigh-ins of the 28
    days ending that day; None with fewer than 8 values. One pass over ``days`` (oldest first)."""
    nd = 1 if name.endswith("_pct") else 2
    vals = [(d.date, v) for d in days if d.morning and (v := _measure(d.row, name)) is not None]
    out: list[float | None] = []
    lo = hi = 0
    for day in at:
        while hi < len(vals) and vals[hi][0] <= day:
            hi += 1
        while lo < hi and vals[lo][0] <= day - timedelta(days=COMP_DAYS):
            lo += 1
        out.append(_mean([v for _, v in vals[lo:hi]], COMP_MIN_N, nd))
    return out


def composition(days: Sequence[DayWeight], end: date) -> dict[str, dict[str, float]]:
    """28-day means of each composition measure from morning weigh-ins only, against the previous 28 days; a
    measure with fewer than 8 values in either window is left out."""
    out: dict[str, dict[str, float]] = {}
    for name in COMPOSITION:
        b, a = measure_means(days, (end - timedelta(days=COMP_DAYS), end), name)
        if a is not None and b is not None:
            out[name] = {"recent": a, "previous": b}
    return out


def change(comp: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """The change of weight between the two composition windows, split into fat and fat-free mass, from the same
    morning weigh-ins (``composition``): ``weight_kg`` = ``fat_kg`` + ``lean_kg``, the changes of the two 28-day means
    (fat-free mass = weight − fat mass, so the sum is the change of their mean weight). None without both measures or
    when the change is under ``SHARE_MIN_CHANGE_KG``. ``fat_share`` and ``lean_share`` (0–1, summing to 1) only when
    both masses moved the way of the total; when one went the other way a share would be below 0 or above 1, and the
    two changes in kg say it instead."""
    fm, ffm = comp.get("fat_mass_kg"), comp.get("fat_free_mass_kg")
    if not fm or not ffm:
        return None
    fat = round(fm["recent"] - fm["previous"], 2) + 0.0  # + 0.0: no -0.0
    lean = round(ffm["recent"] - ffm["previous"], 2) + 0.0
    total = round(fat + lean, 2) + 0.0
    if abs(total) < SHARE_MIN_CHANGE_KG - 1e-9:
        return None
    out = {"weight_kg": total, "fat_kg": fat, "lean_kg": lean}
    if fat * total >= 0 and lean * total >= 0:
        out["fat_share"] = round(fat / total, 2) + 0.0
        out["lean_share"] = round(1 - out["fat_share"], 2) + 0.0
    return out


def lean_loss(ch: dict[str, float] | None) -> bool:
    """The change the brief flags and the dashboard warns about: a loss with at least ``LEAN_SHARE_FLAG`` of it in the
    fat-free mass, or a loss with the fat mass up (all of it, and more, fat-free)."""
    if not ch or ch["weight_kg"] >= 0:
        return False
    if "lean_share" in ch:
        return ch["lean_share"] >= LEAN_SHARE_FLAG - 1e-9
    return ch["fat_kg"] > 0


def _weeks(days: Sequence[DayWeight], end: date, n: int = 4) -> list[dict[str, Any]]:
    """Weekly means of the last ``n`` calendar weeks (Monday first, the current one in progress), newest first."""
    monday = end - timedelta(days=end.weekday())
    out = []
    for w in range(n):
        start = monday - timedelta(weeks=w)
        sel = [d for d in days if start <= d.date <= min(start + timedelta(days=6), end)]
        morning = [d for d in sel if d.morning]
        fat = [v for d in morning if (v := d.row.fat_ratio) is not None]
        muscle = [d.row.muscle_mass_kg for d in morning if d.row.muscle_mass_kg is not None]
        out.append({"start": start.isoformat(), "n": len(sel), "weight_kg": _mean1([d.kg for d in sel]),
                    "fat_pct": _mean1(fat), "muscle_mass_kg": _mean1(muscle)})
    return out


def _mean1(values: Sequence[float]) -> float | None:
    """A mean shown as it is (the 28-day pack's weekly table): one decimal, by the display rule (``half_up``)."""
    return float(half_up(statistics.fmean(values), 1)) if values else None


def _morning_deviation(accepted: Sequence[DayWeight], i: int) -> tuple[float, float] | None:
    """(reference, % away from it) of the morning weigh-in ``accepted[i]``: the reference is the median of the last 3
    accepted morning weights of the 7 days before it; None when it is not a morning weigh-in or has fewer than 2."""
    a = accepted[i]
    if not a.morning:
        return None
    ref = [d.kg for d in accepted[max(0, i - NOTE_REF_DAYS):i]
           if d.morning and (a.date - d.date).days <= NOTE_REF_DAYS][-NOTE_REF_N:]
    if len(ref) < NOTE_REF_MIN:
        return None
    med = statistics.median(ref)
    return med, (a.kg - med) / med * 100


def unexplained(accepted: Sequence[DayWeight], as_of: date) -> dict[str, Any] | None:
    """Today's morning weigh-in when it has no note and is unusually far from the recent mornings.

    The reference is the median of the last 3 accepted morning weights of the 7 days before: close in time, so a
    steady loss or a return after weeks away is not "something different" (the smoothed trend lags a cut by most of
    the threshold, and after a gap it is weeks old), and one odd day among the three does not move it. Mornings only,
    on both sides: an evening reading is a kilo up as a matter of course. "Unusually": at least ``NOTE_ASK_PCT``, and
    at least ``NOTE_USUAL_SD`` standard deviations of the athlete's own deviations of the last 28 days (8 of them at
    least, days with a note left out), so somebody whose weight swings by a kilo every day is not asked every other
    morning. Today only:
    tomorrow the athlete no longer remembers, and the question would come back in every conversation. ``date``,
    ``time`` and ``weight_kg`` are the stored row's, so sending them back with a note updates exactly that row
    (docs/BODY.md "Merge", rule 1)."""
    if not accepted:
        return None
    last = len(accepted) - 1
    a = accepted[last]
    dev = None if a.date != as_of or a.row.note else _morning_deviation(accepted, last)
    if dev is None:
        return None
    med, raw = dev
    first = next(k for k, d in enumerate(accepted) if (a.date - d.date).days < NOTE_USUAL_DAYS)
    # days with a note are explained, not usual: three pizzas in a month must not hide the fourth
    usual = [x[1] for k in range(first, last)
             if not accepted[k].row.note and (x := _morning_deviation(accepted, k)) is not None]
    limit = NOTE_ASK_PCT
    if len(usual) >= NOTE_USUAL_MIN:
        limit = max(limit, round(NOTE_USUAL_SD * statistics.pstdev(usual), 2))
    pct = round(raw, 2)
    if abs(pct) < limit:
        return None
    return {"date": a.date.isoformat(), "time": a.row.time, "weight_kg": a.kg, "ref_kg": round(med, 2),
            "delta_kg": round(a.kg - med, 2), "pct": round(pct, 1)}


def summarize(rows: Sequence[BodyRow], as_of: date, *, ftp: float | None = None, own_log: bool = False,
              morning_window: Sequence[str] = MORNING_WINDOW, outlier_pct: float = OUTLIER_PCT,
              include_flags: bool = False) -> dict[str, Any] | None:
    """Everything the packs and ``get_weight`` show, as of ``as_of`` (rows after it are ignored: past-date briefs).
    None when there is no row up to that day. JSON-able; ``flags`` (Italian sentences) only when ``include_flags``,
    so the builder (which adds them to the brief's flags) gets them and a programmatic consumer does not."""
    rows = [r for r in rows if r.date <= as_of]
    if not rows:
        return None
    last = max(rows, key=lambda r: r.key)  # the newest weigh-in as recorded, whatever its time of day
    days = representative(rows, morning_window)
    accepted, excluded = screen(days, outlier_pct)
    out: dict[str, Any] = {"weigh_ins": len(rows), "last": last.as_dict(), "days_since_last": (as_of - last.date).days}
    ts = trend_series(accepted)
    t = round(ts[-1], 2) if ts else None
    if t is not None:  # always: the first day has no reference, so it is never excluded
        out["trend_kg"] = t
        out["trend_date"] = accepted[-1].date.isoformat()  # the last accepted day: what the trends are based on
    u = unexplained(accepted, as_of) if own_log else None
    if u is not None:
        out["unexplained"] = u
    m7 = _mean([d.kg for d in _window(accepted, as_of, 7)], MEAN7_MIN)
    m28 = _mean([d.kg for d in _window(accepted, as_of, 28)], MEAN28_MIN)
    out.update({k: v for k, v in (("mean7_kg", m7), ("mean28_kg", m28)) if v is not None})
    sl = slope(accepted, as_of)
    if sl is not None:
        out["slope_kg_week"], out["slope_pct_week"] = sl
    comp = composition(accepted, as_of)
    if comp:
        out["composition"] = comp
    ch = change(comp)
    if ch is not None:
        out["change"] = ch
    if ftp and t:
        out["w_per_kg"] = round(ftp / t, 2)
    recent_excluded = [d for d in excluded if (as_of - d.date).days < EXCLUDED_DAYS]
    if recent_excluded:
        out["excluded"] = [{"date": d.date.isoformat(), "weight_kg": d.kg} for d in recent_excluded]
    out["weeks"] = _weeks(accepted, as_of)
    if include_flags:
        out["flags"] = flags(out, accepted, as_of, outlier_pct)
    return out


def flags(s: dict[str, Any], accepted: Sequence[DayWeight], as_of: date,
          outlier_pct: float = OUTLIER_PCT) -> list[str]:
    """The flags of docs/METRICS.md (Italian, for the brief). The age of the last weigh-in is added by the caller,
    which knows whether the source is a log the owner keeps."""
    f: list[str] = []
    pct = s.get("slope_pct_week")
    if pct is not None:
        rate = f"{dec(s['slope_kg_week'], 2, True)} kg/settimana, {dec(pct, 1, True)}%"
        if pct <= FAST_LOSS_STRONG_PCT_WEEK:
            f.append(f"Peso in calo rapido ({rate}): rischio di energia insufficiente per l'allenamento, verificare "
                     "l'alimentazione")
        elif pct <= FAST_LOSS_PCT_WEEK:
            f.append(f"Peso in calo veloce ({rate}): attenzione al recupero")
        elif pct >= GAIN_PCT_WEEK:
            f.append(f"Peso in aumento ({rate})")
    if len(accepted) >= 2:
        a, b = accepted[-1], accepted[-2]
        # Two morning weigh-ins only: from an afternoon to the next morning a kilo less is ordinary (seen in the
        # owner's first weigh-ins), not a signal.
        if (as_of - a.date).days <= 1 and (a.date - b.date).days == 1 and a.morning and b.morning:
            swing = (a.kg - b.kg) / b.kg * 100
            if abs(swing) >= FLUID_SWING_PCT:
                note = f"; nota della pesata: «{a.row.note}»" if a.row.note else ""
                # the difference of two stored (2-decimal) weights, rounded to 2 first: 71.15 − 70.0 is 1.15, not
                # 1.1500000000000057 or 1.149999…
                f.append(f"Peso {dec(round(a.kg - b.kg, 2), 1, True)} kg ({dec(swing, 1, True)}%) rispetto al giorno "
                         "prima: probabile variazione di liquidi (sudorazione, carboidrati, sale), non di "
                         f"massa{note}")
    ch = s.get("change")
    if ch and lean_loss(ch):
        lost = f"Calo di peso di {dec(-ch['weight_kg'], 1)} kg in {COMP_DAYS} giorni (pesate del mattino)"
        if "lean_share" in ch:
            what = f"{lost}, {dec(ch['lean_share'] * 100, 0)}% massa magra secondo la bilancia"
        else:  # the fat mass went up while the weight went down: a share of the loss would be above 100 %
            what = (f"{lost}: massa magra {dec(ch['lean_kg'], 1, True)} kg, massa grassa {dec(ch['fat_kg'], 1, True)} "
                    "kg secondo la bilancia, quindi tutto di massa magra")
        f.append(f"{what} (da confermare: la bioimpedenza risente dell'idratazione)")
    if s.get("excluded"):
        n = len(s["excluded"])
        f.append(f"{n} pesat{'a esclusa' if n == 1 else 'e escluse'} dalle medie negli ultimi {EXCLUDED_DAYS} giorni "
                 f"(oltre il {outlier_pct:g}% dalla mediana recente: un'altra persona sulla bilancia o una lettura "
                 "sbagliata?)")
    return f


def old_weigh_in_flag(s: dict[str, Any], as_of: date) -> str | None:
    """Raised on the age of the last **accepted** weigh-in (``trend_date``), the one the trends rest on: a newer
    reading excluded as an outlier does not make them current."""
    age = (as_of - date.fromisoformat(s["trend_date"])).days if s.get("trend_date") else s["days_since_last"]
    if age <= OLD_WEIGH_IN_DAYS:
        return None
    if age != s["days_since_last"]:
        return (f"Ultima pesata accettata {age} giorni fa (le più recenti sono escluse come anomale): le tendenze "
                "del peso non sono aggiornate")
    return f"Ultima pesata {age} giorni fa: le tendenze del peso non sono aggiornate"
