# Metrics

How `garmin-coach` derives its training metrics from the cached Garmin data (PLAN §7). Everything is computed
locally, deterministically, with no LLM involved. These metrics **approximate, they do not reproduce** Garmin's
proprietary Training Status, Training Readiness or Load Focus, which the Personal API does not expose.

The derived layer lives in the `metrics_daily` table. It is recomputed after every sync that stored new data, and
on demand when `context` finds that the underlying tables changed (a fingerprint of row counts and `updated_at`).

## Daily load

- **Per activity:** Garmin's `activityTrainingLoad` (EPOC-based) when present.
- **Fallback when it is missing** (older activities, some swims and walks): Banister TRIMP
  `TRIMP = minutes × HRr × a × e^(b × HRr)`, with `HRr = (avgHR − restHR) / (maxHR − restHR)` clipped to 0–1,
  `a = 0.64, b = 1.92` for men and `a = 0.86, b = 1.67` for women.
  - `restHR` is that day's resting HR (else the one Garmin uses for the zones, else 50).
  - `maxHR` is `athlete.yaml max_hr`, else Garmin's zone max.
  - TRIMP is multiplied by a **calibration factor**: the median of `load / TRIMP` over activities that have both
    (at least 10, clamped to 0.3–3), so the fallback speaks Garmin's units.
- **Per day:** sum over the day's activities (local start date). A day without activities is a real 0 (rest),
  not missing data. Multisport activities are a single row in the API (no children), so there is no double counting.
- An activity without load and without heart rate (for example a strength session without a strap) counts 0.

## ATL, CTL, TSB

Exponentially weighted moving averages of the daily load, one value per calendar day, starting at 0 on the first
day with an activity:

- `x_t = x_{t−1} + (load_t − x_{t−1}) × (1 − e^(−1/τ))`
- **ATL** (acute, "fatigue"): τ = 7 days. **CTL** (chronic, "fitness"): τ = 42 days.
- **TSB** (form) for day t = `CTL_{t−1} − ATL_{t−1}`: the form going *into* the day, so today's session does not
  change today's TSB.
- **Relative form** = `TSB / CTL_{t−1}`. It is comparable whatever the absolute load scale and is what the
  readiness score and the flags use (flag below −30%).

## ACWR

`acute:chronic workload ratio = sum of the last 7 days / (sum of the last 28 days / 4)` (rolling, uncoupled).
It is undefined with less than 28 days of history or when the 28-day load is 0. Flags: **> 1.5** (spike: injury risk
rises) and **< 0.8** (detraining, taper or a break).

## Monotony and strain (Foster)

Over the last 7 days: `monotony = mean / population standard deviation`, `strain = weekly load × monotony`.
Monotony is undefined when every day has the same load (standard deviation 0). Flag at **≥ 2.0**.

## Recovery

- **HRV:** Garmin's overnight average, its status and the baseline bounds of `HrvSummaryDTO.baseline`
  (`balancedLow`–`balancedUpper` = "normal range"). Derived: the number of *consecutive* most recent nights below
  the normal range, and the 7-night least-squares slope (ms/day).
- **Resting HR delta:** today's resting HR minus the 7-day average (Garmin's `lastSevenDaysAvgRestingHeartRate`,
  else the mean of the previous 7 days when at least 4 exist). Flag at **≥ +5 bpm**.
- **Sleep:** score, duration against Garmin's sleep need, stages, 7-night averages. Flags: score < 60, or more
  than 60 minutes below the need.
- **Body Battery:** value at wake time (only present in the single-day summary, so only for recent days), daily
  high/low. Flag below 50 at wake.

## Readiness (heuristic)

A 0–100 rule-based score, labelled everywhere as a heuristic. Component weights:

| Component | Weight | Points (fraction of the weight) |
|---|---:|---|
| HRV | 30 | status BALANCED 1.0, UNBALANCED 0.6, LOW 0.35, POOR 0.15; minus 0.25 after 1 night below the normal range, minus 0.5 after 3+ nights (Garmin's status follows the weekly average and can stay BALANCED while the last nights drop) |
| Sleep score | 25 | score / 100 |
| Body Battery at wake | 20 | value / 100 |
| Resting HR delta | 15 | ≤ 0: 1.0 · +1…+2: 0.8 · +3…+4: 0.5 · ≥ +5: 0.2 |
| Form (relative TSB) | 10 | ≥ −10%: 1.0 · ≥ −30%: 0.6 · ≥ −50%: 0.3 · below: 0 |

Missing components are dropped and the remaining weights rescaled; with less than 50 of the 100 weight points
available the score is not computed. The reasons (one line per component) and the missing components are shown
with the score. Labels: ≥ 80 high, ≥ 60 good, ≥ 40 reduced, below low.

**Known limit:** with a high chronic load, a single hard day moves ATL and TSB only a little, so the day after a race
can still score high. The daily brief therefore adds a separate flag when **yesterday's load is ≥ 2× the chronic
daily load** (CTL). Local or muscular pain reported by the athlete always outweighs the score (coaching rule).

## Fitness indicators (instead of VO2max)

The Personal API does not provide VO2max: `vO2MaxValue` is empty on every activity, and neither the activity detail
nor fitness age exposes it. Fitness trends therefore use **efficiency on steady aerobic sessions** (≥ 30 minutes,
average HR ≤ 90% of the sport's threshold HR, or ≤ 150 bpm if unknown):

- **Running:** metres per heartbeat = grade-adjusted speed (or average speed) × 60 / average HR.
- **Cycling:** watts per bpm = normalized power (or average power) / average HR.
- Indoor and outdoor are kept apart (treadmill and trainer numbers are not comparable with outdoor ones). Shown as
  the mean of the last 4 weeks against weeks 5–13, with the number of sessions.

Other indicators:
- **Mean-maximal power** (5 s, 1', 5', 20', 60'): best values over 90 days from Garmin's `maxAvgPower_*`, outdoor
  and indoor separately.
- **HR zone distribution:** share of time in Garmin's zones 1–5 from `hrTimeInZone_*`, over 7 and 28 days.
- **Thresholds:** LTHR per sport from Garmin's HR zones, the latest per-activity `lactateThresholdBpm` with its date,
  FTP from `athlete.yaml` and from Garmin's activity detail (`functionalThresholdPower`).

## Event phases

Days to each future event and a phase by weeks out: **base** ≥ 12 weeks, **build** 4–12, **peak** 2–4,
**taper** < 2, **race week** ≤ 7 days, **race day** 0. Each phase comes with a one-line generic focus; the coach adapts
it to the athlete's rules and constraints.

## Weight and body composition (`metrics/body.py`, docs/BODY.md)

Heuristics over the weigh-ins of **one source**: the body log (`body-log.csv`) when it has a valid row, else Garmin's
weigh-ins in the cache, else the weight written in `athlete.yaml` (a single value: no trend). Sources are never
mixed. Everything is computed "as of" the day of the pack, from the rows up to it, so a past-date brief shows the
numbers of that day. Thresholds are named constants in `metrics/body.py`.

**Rounding.** Every body number shown is rounded half away from zero on its shortest decimal form (`context/fmt.half_up`
and `fmt.dec`, the Jinja filter `dec`, `insights.n_it`; the page's `nf` does the same), so the brief, the packs, the
flags and the dashboard show the same value the same way: 70.05 is 70.1 everywhere, and a zero carries no sign. Shown
as stored instead: the measures of the «Ultima pesata» line and the weight of the «senza nota» line.

- **Representative weigh-in of a day:** the earliest one with a time inside `body.morning_window` (default
  03:00–12:00, "morning"); else the earliest with a time; else the one without a time. Only representative weights
  enter the metrics below; the other readings of the day stay in the log and in `get_weight`.
- **Outlier guard:** a representative weight more than `body.outlier_pct` (3 %) away from the median of the previous
  7 representative weights *of the last 14 days* is excluded from every metric and reported (somebody else on the
  scale, a misread value). With fewer than 3 such weights there is no guard. The reference counts excluded days too
  (D-098): a single wrong reading cannot move a median of 7, and a real change (a holiday, a cut) is accepted again
  from the 5th weigh-in instead of being excluded for good.
- **Trend:** gap-aware exponential smoothing, `trend_t = trend_{t−1} + (w_t − trend_{t−1}) × (1 − e^(−Δdays/7))`,
  started at the first accepted weight. It lags a steady change by about a week of that change.
- **Means:** 7 and 28 days, from at least 3 and 8 accepted values.
- **Slope:** least-squares line over the accepted values of the last 28 days (at least 8 values over at least 14
  days), in kg/week and in % of the window's mean weight per week.
- **Composition:** bio-impedance moves with hydration and time of day, so single readings are never interpreted.
  28-day means of fat %, fat mass, fat-free mass, muscle mass and water %, **from morning weigh-ins only**, against
  the previous 28 days; a measure with fewer than 8 values in either window is left out. Fat % comes from fat mass
  and the reverse when only one is given; fat-free mass = weight − fat mass.
- **Change of weight, fat and lean** (`change` in the summary): when the composition has both fat mass and fat-free
  mass, `fat_kg` and `lean_kg` are the differences of the 28-day means (morning weigh-ins of the two composition
  windows, 8 values at least in each); `weight_kg` is their sum, so the split and the total come from the same
  weigh-ins (fat-free mass = weight − fat mass, the sum is the change of their mean weight). It is present only when
  |`weight_kg`| ≥ 1.0 kg. `fat_share` and `lean_share` (0–1, summing to 1) are given only when both differences have
  the sign of the total; when one went the other way a share would be below 0 or above 1 and the two changes in kg
  say it instead. These are the scale's estimates.
- **Power to weight:** `athlete.yaml ftp / trend`.
- **Weekly means** (28-day pack): the last 4 calendar weeks (Monday first, the current one in progress), newest first;
  the weight is the mean of the accepted representative weights, fat % and muscle mass of the morning ones, each
  rounded to one decimal by the rounding rule above. The table is `| Settimana | Giorni | Peso medio | Grasso % |
  Muscoli kg |`, where `Giorni` counts the days with an accepted weigh-in, and a footnote says what a day's weight is
  (its first morning weigh-in, else the first with a time, else the one without) and that excluded readings do not
  count.

Flags (appended to the brief's flags):

| Flag | Rule |
|---|---|
| Last weigh-in is old | the last **accepted** weigh-in (the one the trend rests on) is more than 10 days old, so a newer reading excluded as an outlier does not hide it; only when the source is the body log (Garmin's or a hand-written weight would flag forever) |
| Fast loss | slope ≤ −0.75 % of body weight per week; ≤ −1 % with stronger wording (a fuelling risk in training) |
| Gain | slope ≥ +0.5 % per week |
| Fluid swing | the last representative weight (today or yesterday) differs by ≥ 1.5 % from the day before's, both morning weigh-ins (an afternoon reading followed by a morning one is a kilo apart as a matter of course); the flag quotes the newer weigh-in's note when it has one |
| Lean share of a loss | the `change` above is a loss (`weight_kg` < 0) and either `lean_share` ≥ 0.40, or the fat mass went up while the weight went down (no share: all of the loss, and more, is fat-free). Sentences: «Calo di peso di 1.5 kg in 28 giorni (pesate del mattino), 45% massa magra secondo la bilancia (da confermare: la bioimpedenza risente dell'idratazione)»; with the fat up: «…: massa magra -1.6 kg, massa grassa +0.4 kg secondo la bilancia, quindi tutto di massa magra…». The 28-day pack words the same two cases |
| Excluded readings | outliers in the last 14 days, with their number |

**Unexplained weigh-in** (`unexplained` in the summary, a line of the brief's section, not a flag; only when the
source is the body log): today's representative weigh-in, when it is a morning one, is accepted and has no `note`,
is unusually far from the recent mornings. The reference (`ref_kg`) is the median of the last 3 accepted morning
weights of the 7 days before it (at least 2): close in time, so a steady loss or the first weigh-in after weeks away
is not "something different", and one odd morning does not move it. "Unusually far": at least `NOTE_ASK_PCT` (1.2 %
of body weight, on the percentage rounded to two decimals) and at least twice the standard deviation of the same
deviation over the athlete's own last 28 days (8 values at least, days with a note left out), so a weight that
swings by a kilo every day is not asked about every other morning. Simulated on 140 days with a day-to-day noise
of 0.3 to 0.7 kg, stable or losing up to 0.75 kg a week: 1 to 8 % of the days with daily weigh-ins, up to 18 %
weighing every other day during the fastest loss. A single +1.0 kg morning is asked about in roughly two cases
out of three at 0.3 kg of noise, one in three at 0.5 kg: it is a prompt for the unusual, not a detector. It carries `date`, `time` and `weight_kg` of
the stored row, `ref_kg`, `delta_kg` and `pct` (weigh-in minus reference); the coach asks what was different and
records the answer as that weigh-in's note (D-101). A note is context: it never changes a metric and never excludes
a weigh-in.

Problems of the file itself (unreadable rows, a broken header) are reported with the other personal files.
