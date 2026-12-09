# Body log — design and work plan (Phase 7)

> **Audience:** the implementing model and the project owner. Same conventions as [PLAN.md](PLAN.md): follow the
> phases in order, finish each phase's acceptance criteria before the next, respect the hard rules of PLAN §0.
> This document guides the implementation and is **removed when the work is done**: the lasting content moves to
> `docs/BODY.md` (schema and rules), `docs/METRICS.md` (formulas) and `docs/DECISIONS.md` (the entries of §12), as
> was done for the FIT and coaching-state designs.
>
> **Goal in one sentence:** give the coach the owner's weight and body-composition history, kept in one text file of
> the profile folder (so both machines share it), filled by the assistant or by an import, and used by the packs,
> the tools and the dashboard, with no new network call from garmin-coach.

---

## 1. Why this shape

### 1.1 Facts (2026-12-08)
- The owner weighs on a Withings Body Fit scale. The Garmin account holds almost no weigh-ins (five, weight only,
  entered through the Garmin Connect website on 2026-12-08).
- **Withings' free API is not available to the owner**: accounts created after 2026-10-12 need a paid Withings+
  subscription to share data with free-plan applications, and the owner's account dates from 2026-12-07. The
  sibling project `withings-coach` (an API client with its own cache) is therefore suspended.
- **Garmin cannot be the store through garmin-coach**: the Personal API is read-only (26 `GET` endpoints, no
  upload). Writing weigh-ins to Garmin by program needs the unofficial account login, which breaks hard rules 2 and
  4 of PLAN §0. Rejected.
- What remains free is the Withings website, which the owner's assistant (Claude with a browser, on the Mac) can
  read in the owner's logged-in session, and Withings' account data export (a CSV file, **to verify** that it is
  offered to this account and what its columns are).

### 1.2 Decisions
1. **One home for body data: `body-log.csv` in the profile folder.** Not Withings (no API, and the owner does not
   want the archive to depend on reading a website), not Garmin (no write access), not the SQLite cache (it is per
   machine and rebuilt from Garmin's raw payloads: anything written only there is lost on the other machine and on
   `normalize --all`).
2. **No database table and no migration.** The file is small (one row per weigh-in: ten years are under 4 000 rows)
   and local, so it is parsed when needed, like `athlete.yaml`. There is no second copy to keep in step and nothing
   to rebuild in the cache. The existing `weight` table keeps holding what Garmin returns, untouched.
3. **A text file, not FIT files.** A wrong reading can be corrected in an editor; rows are keyed, so two copies of
   the file (a sync conflict, a backup, an import) merge by union. A FIT weight file can be generated from the log
   at any time (§9), the reverse is harder.
4. **garmin-coach never contacts Withings.** No credentials, no HTTP call, no browser automation in the program.
   Reading the Withings website is something the assistant does with its own browser tool, in the chat; the program
   only offers a local write tool and an importer. Hard rules 2–6 of PLAN §0 stay as they are.
5. **One source at a time for weight.** When the log has at least one row, every consumer reads weight from the log
   and ignores Garmin's weigh-ins and `athlete.yaml`'s manual weight. No merging across sources (§6).

### 1.3 Out of scope
- Any Withings API client, any upload to Garmin by program, any scheduler.
- Segmental composition and the advanced Withings metrics (the Body Fit does not produce them).

### 1.4 Risks the owner accepts
- **Numbers read off a web page by a model can be wrong** (a misread digit, a changed page layout). Bounded by the
  ranges of §2.1, the outlier guard of §5, the visible old → new report of every overwrite (§2.3) and the fact that
  the file can be corrected by hand. Not eliminated.
- **Withings' terms of use may restrict automated access to its website.** The program does not access it; the
  owner's assistant does, in the owner's session, at the owner's request. It is the owner's decision. The fallback
  that needs no automation is Withings' own data export
  (<https://support.withings.com/hc/en-us/articles/201491377>), imported with `body import` (§3), or dictating the
  weigh-in in the chat.
- **Health data in a cloud-drive folder.** Same exception as the coaching state (D-085): a personal account, never a
  work one. The local backups stay in the app data directory.

---

## 2. The file

`body-log.csv` in `Paths.config_dir` (local `<app data>/config/`, or the linked shared folder). Added to
`settings.PROFILE_FILES`, so `profile link` / `unlink` copy it and `profile.conflict_copies` reports its conflict
copies. Optional: no file means "no body data yet", never a problem.

### 2.1 Format written by garmin-coach
UTF-8, LF line endings, comma separator, dot decimals, header on the first line, no comment lines, rows sorted by
`date`, `time`. Written with the `csv` module (minimal quoting).

| Column | Unit / format | Required | Accepted range | Notes |
|---|---|---|---|---|
| `date` | `YYYY-MM-DD`, the local day shown by the scale's account | yes | not in the future | |
| `time` | `HH:MM`, local wall clock | no | | empty when unknown (a dictated weight) |
| `weight_kg` | kg | yes | 20–300 | |
| `fat_pct` | % of body weight | no | 2–70 | |
| `fat_mass_kg` | kg | no | 0.5–200 | |
| `muscle_mass_kg` | kg | no | 5–150 | |
| `bone_mass_kg` | kg | no | 0.5–10 | |
| `water_pct` | % of body weight | no | 20–85 | |
| `bmi` | kg/m² | no | 10–70 | |
| `visceral_fat` | the scale's index | no | 0–60 | |
| `bmr_kcal` | kcal/day | no | 500–5000 | |
| `heart_rate_bpm` | bpm | no | 25–220 | standing heart rate |
| `source` | `withings`, `withings-export`, `manual`, `garmin` | yes | | where the row came from |
| `note` | free text, at most 120 characters | no | | whitespace-collapsed and passed through `secrets.redact` |

Values are stored **as given**: nothing derived is written. Derived on load: `fat_mass_kg` from `fat_pct` (and the
reverse) when only one is present, `fat_free_mass_kg = weight − fat mass`. Numbers are written with at most two
decimals (`weight_kg`, masses), one decimal (percentages, BMI) or none (`bmr_kcal`, `heart_rate_bpm`).

### 2.2 Tolerant reading (the owner may edit the file by hand, or open it in a spreadsheet)
- Encoding `utf-8-sig` (a BOM is accepted). Delimiter sniffed between `,` and `;`. Decimal comma accepted when the
  delimiter is `;` or the value is quoted. Dates as `YYYY-MM-DD` or `DD/MM/YYYY`. Times as `HH:MM` or `HH:MM:SS`.
- Columns are matched by header name, case-insensitive, in any order. **Unknown columns are preserved**: they are
  read as text and written back unchanged, after the known ones.
- Loading **never raises**. A row that cannot be parsed, or whose values break a range, is skipped and reported as
  one problem line (`body-log.csv: riga 12 non valida (weight_kg)`), at most five lines plus a count. Skipped rows
  are **kept verbatim on rewrite** (appended after the valid rows, in their original order), so a save never
  deletes what a human typed. A missing file is no data and no problem; an unreachable shared folder is reported
  once by the existing profile problem (D-087), not again here.

### 2.3 Identity and merge
A weigh-in is identified by `(date, time)`, `time` possibly empty. Adding a row `n` to the log:
1. **Same key** → merge into the existing row: each non-empty value of `n` replaces the stored one, empty values of
   `n` keep the stored ones (`source` and `note` follow the same rule).
2. **Same weigh-in under another key** → also a merge. This is the case when: the dates are equal, the weights
   differ by at most 0.05 kg, and either one of the two times is empty, or the times differ by at most 2 minutes
   **and the two rows come from different sources**. The merged row keeps the non-empty time (the earlier one when
   both exist). *Amended in 7.1b:* the owner's export holds two weigh-ins 93 seconds and 0.03 kg apart; without
   the source condition they were merged and every re-import flipped them. Two timed readings of one source are
   two weigh-ins; only the same reading arriving by two paths (chat and export) can carry slightly different times.
3. Otherwise → a new row.

The `source` alone is not a change (amended in 7.1b): the same weigh-in recorded from the chat and found again in
the export stays `unchanged`; when another value changes, the source follows the row that brought it. *Amended in
7.4b (D-101):* a merge that changes only the `note` keeps the stored source: the reason of a weigh-in, dictated in
the chat, does not turn a reading of the scale into a manual one (the importers follow the same rule).

The result of an add is reported per row as `added`, `updated` (something changed) or `unchanged`. **An `updated`
row lists every value it replaced** (`changes: {"weight_kg": [74.2, 72.4]}`, old then new), so an overwrite is never
silent: a same-key row with a different weight is treated as a correction (a re-read, or "it was 72.4, not 74.2"),
and the caller sees it. Two real weigh-ins of the same day must therefore carry their times. Adding is
therefore idempotent: replaying the same history twice changes nothing, and a later reading that carries more
measures completes the earlier one.

### 2.4 Writing
One function, `body.add_rows(paths, rows, now) -> AddResult`, used by the tool, the CLI and the importer:
- take a `filelock` lock on `<app data>/body-log.lock` (app data, not the shared folder), re-read the file, merge;
- when nothing changed, do not touch the file;
- otherwise write `body-log.csv.tmp` next to the target and `os.replace` it (same pattern and same caveat as
  `state.save_state`, D-088), then copy the file just written to
  `<app data>/backups/body-log.bak-<YYYYMMDD-HHMMSS>.csv` (local; keep the newest `body.backups`, default 20; the
  `.bak-` form is the one `profile.unlink` already uses and can never be taken for a sync conflict copy). Before
  writing, the version being replaced is copied too when it is not already the newest backup (a hand edit, the
  other machine). *Amended in 7.1b:* the first design copied only the previous version, so a log written once and
  then lost could not be restored; now the newest backup is always the log's last state;
- the folder comes from `Paths.writable_config_dir()`: a linked folder that is not reachable raises
  `ProfileUnavailable` and nothing is written (D-087).

Removing a row is a hand edit, or `garmin-coach body remove DATE [TIME]` (same lock, backup and atomic write). There
is no MCP tool that deletes.

---

## 3. Rebuilding the log ("backfill")

The log must be recoverable when it is empty, lost or incomplete. Every path below ends in `body.add_rows`, so all
of them are idempotent and can be combined.

| From | How | Carries |
|---|---|---|
| The other machine | nothing to do: the file arrives with the shared profile folder | everything |
| A sync conflict copy, an old copy, a local backup | `garmin-coach body import <file>` (the file is in the log's own format) or `garmin-coach body restore [--list] [NAME]` | everything |
| Withings, whole history, through the assistant | the assistant reads the measurement history on the Withings website and replays it with `log_weigh_ins` in batches (§7) | what the website shows |
| Withings' account export (free; reported to carry weight, fat mass, bone mass, muscle mass, hydration) | `garmin-coach body import <weight.csv>` | exact header **to verify** on a real export (§10 Q2) |
| Garmin | `garmin-coach body import --from-garmin`: copies the rows of the cache's `weight` table for days that have no log row (`source = garmin`) | weight; composition only if Garmin has it |
| A spreadsheet of the owner | `garmin-coach body import <file.csv>` with the log's column names | whatever columns it has |

`body import` detects the format from the header: the log's own columns, or the Withings export. **Verified on the
owner's export (2026-12-08):** a zip with one CSV per data type; the weigh-ins are in `weight.csv`, comma-separated,
UTF-8, newest first, header in the account's language:
`Data,"Peso (kg)","Massa grassa (kg)","Massa ossea (kg)","Massa muscolare (kg)","Idratazione (kg)",Commenti`
(the export's `README.txt` gives the English names: `Weight`, `Fat mass`, `Bone mass`, `Muscle mass`, `Hydration`,
all in kg). `Data` is `"YYYY-MM-DD HH:MM:SS"`, local time; decimals use a dot; an empty cell is a measure not taken.
Mapping: weight → `weight_kg`, fat mass → `fat_mass_kg`, bone → `bone_mass_kg`, muscle → `muscle_mass_kg`,
hydration (kg) → `water_pct = hydration / weight × 100`, comment → `note`, `source = withings-export`. The export
carries no fat %, BMI, visceral fat, BMR or heart rate. Recognise the columns by position *and* by the unit `(kg)`
in the header, with the Italian and English names both accepted; any other unit (`lb`, `st`) is refused with a
clear message rather than guessed. Rows `HH:MM:SS` exactly at `00:00:00` are old entries without a time: import
them with an empty `time`. `--dry-run` prints the counts (`added`, `updated`, `unchanged`, `invalid`) and writes nothing.
The import is all-or-nothing for the file: a file with invalid rows is refused unless `--skip-invalid` is given.

---

## 4. Code layout

| File | Content |
|---|---|
| `src/garmin_coach/body.py` (new) | Pure module, no MCP or network imports, in the style of `state.py`: the row model (pydantic), `load_body_log(paths) -> BodyLog` (rows, problems, kept-verbatim lines, extra columns), `add_rows`, `remove_row`, backups, the two import parsers, `weigh_ins(conn, inputs, start, end)` (the single accessor of §6) |
| `athlete.py` | `load_inputs` also loads the body log, **once**, into `Inputs.body` and appends its problems to `Inputs.problems`; every consumer reads it from the `Inputs` it already has (builder, dashboard `Ctx.inputs`, tools) and never parses the file again |
| `src/garmin_coach/metrics/body.py` (new) | Pure functions over a list of rows (§5) |
| `settings.py` | `BODY_LOG_FILE = "body-log.csv"` in `PROFILE_FILES`; `BodySettings` (`morning_window`, `outlier_pct`, `backups`, `max_entries_per_call`) under `Settings.body` |
| `cli.py` | `body` sub-application: `show [--days N] [--json]`, `add DATE WEIGHT [--time … --fat-pct … …]`, `import`, `remove`, `restore`, later `export-fit` |
| `doctor.py`, `status.py` | one check / one block: absent ("none yet"), or rows, first and last date, problems |
| `context/builder.py`, templates | §6 |
| `mcp/tools.py`, `mcp/server.py`, `SKILL.md`, `coach-instructions.md.j2` | §7 |
| `dashboard/data.py`, `insights.py`, `page.html` | §8 |

Nothing in `store/`, `sync/` or `garmin/` changes: no schema version bump, no new endpoint, no new tier. The body
log does **not** enter the metrics fingerprint (`builder.METRICS_INPUTS`, D-065): `metrics_daily` does not depend on
it, and the packs are rendered on demand, so they always read the current file.

---

## 5. Metrics (`metrics/body.py`; formulas go to `docs/METRICS.md`, labelled as heuristics)

**Representative weigh-in of a day.** Among the day's rows: the earliest with a time inside `body.morning_window`
(default 03:00–12:00) → `morning = true`; else the earliest timed row; else the row without a time. **Outlier
guard:** a representative weight more than `body.outlier_pct` (3 %) away from the median of the previous 7
accepted days (*amended in 7.2, D-098: the previous 7 representative weights of the last 14 days, excluded ones
included, so a real change is not excluded for good*) is excluded from every metric and reported (somebody else on
the scale, a misread value); with fewer
than 3 previous accepted days there is no guard.

**Weight trend.**
- `trend_kg`: gap-aware exponential smoothing, `trend_t = trend_{t−1} + (w_t − trend_{t−1}) × (1 − e^(−Δdays/7))`,
  started at the first accepted weight.
- 7-day and 28-day means (at least 3 and 8 accepted values, else none).
- Slope: least-squares line over the accepted values of the last 28 days (at least 8 values spanning at least 14
  days), in kg/week and in % of body weight per week.

**Composition.** Bio-impedance values move with hydration and time of day, so single readings are never
interpreted. 28-day means of fat %, fat mass, fat-free mass, muscle mass and water %, **from morning weigh-ins
only**, against the previous 28 days (at least 8 values in each window, else "not enough data"). When the 28-day
weight mean moved by at least 1.0 kg: the share of the change that is fat mass and the share that is fat-free mass.

**Power to weight.** `athlete.ftp / trend_kg`, when both exist.

**Flags** (Italian sentences, appended to the brief's flags by `builder._flags`):

| Flag | Rule |
|---|---|
| Last weigh-in is old | more than 10 days ago |
| Fast loss | slope ≤ −0.75 % of body weight per week (≤ −1 %: stronger wording): a fuelling risk in training |
| Gain | slope ≥ +0.5 % per week |
| Fluid swing | the last representative weight differs from the previous day's by 1.5 % or more |
| Lean share of a loss | 28-day weight mean down by ≥ 1.0 kg with ≥ 40 % of it fat-free mass ("da confermare") |
| Excluded readings | outliers in the last 14 days, with their number |
| File problems | the loader's problem lines |

Every threshold is a named constant with a test that raises the flag and one that does not.

---

## 6. Consumers

**One accessor.** `body.weigh_ins(conn, inputs, start, end)` returns `(rows, source)`:
`"body-log"` when `inputs.body` has at least one valid row (whatever the requested range); else `"garmin"` with the
rows of the `weight` table; else `"athlete.yaml"` with the manual weight; else nothing. Every consumer below uses
it. Where weight is read today: `builder._athlete` (latest row of the `weight` table, else `athlete.weight_kg`),
`tools.get_weight` (the `weight` table, with `athlete.yaml` as a note) and `dashboard.data.health` (only
`inputs.athlete.weight_kg`, never the table). After the change none of the three reads those directly.

**Token budget.** The body section of the brief is capped at 150 tokens. `context.daily_token_budget` goes from
3 500 to 3 700 (D-062 extended: a full coaching state plus the body block), in `settings.py`,
`config/settings.example.yaml` and PLAN §11.1.

| Consumer | Change |
|---|---|
| `ContextPack` | new optional `body` block: last weigh-in (date, time, weight, measures present), `trend_kg`, means, slope, composition comparison, watts per kilo, `source`, `days_since_last`, excluded count |
| `daily-brief.md.j2` | a short section "Peso e composizione" after "Recupero" (at most ~150 tokens; absent when there is no data at all); the golden file changes; `test_full_state_fits_the_daily_budget` must still pass with a full state **and** a body block |
| `last-28d.md.j2` | replaces the one-line "Peso" with weekly means (weight, fat %, muscle mass) of the last 4 weeks and the composition comparison |
| `athlete.md.j2` | the weight in the profile line is the trend weight with its date and source |
| `get_daily_brief` | the same `body` block as JSON |
| `get_weight(start, end)` | rows from the accessor with every measure, plus `source` and a `summary` (trend, slope, means); description updated in `server.py`. **When the source is the body log the tool does not go through the freshness gate** (today it requests tiers E and C): no Garmin call, no `freshness` in the answer. The gate is used only when the log is empty and Garmin's weigh-ins are the fallback |
| `get_sync_status` | `body_log`: rows, first and last date, days since the last weigh-in, problems |
| `garmin-coach://knowledge/body-log` | the file verbatim, like the other knowledge resources |

Past-date briefs (`get_daily_brief(date=…)`) compute the block "as of" that day from the rows up to it.

---

## 7. Recording weigh-ins from the chat

### 7.1 Tool `log_weigh_ins(entries, source="manual")` — the third write tool, local profile file only
- `entries`: 1 to `body.max_entries_per_call` (200) objects with the columns of §2.1 except `source`
  (`date` and `weight_kg` required). `source`: `manual` (the athlete said it) or `withings` (read from the scale's
  account).
- Validation as in §2.1, plus: no future date. **All or nothing**: if any entry is invalid, nothing is written and
  the answer lists each invalid entry (`index`, field, reason) so the model can fix and resend.
- *As built the answer differs in a few points: see the note under Phase 7.3 and D-099.*
- Answer: `{"added": n, "updated": n, "unchanged": n, "rows": [...the merged rows of this call, at most 20, each
  `updated` one with its `changes` (old, new)...], "last_weigh_in": {...}, "file": "body-log.csv"}`. The skill
  tells the coach to read back to the athlete any replaced weight. No `freshness` (it never touches Garmin). Errors as `{"error":
  …}` through `_safe`, `ProfileUnavailable` included.
- Like the other write tools it never raises and never calls Garmin; it takes the same file lock as the CLI.

### 7.2 Skill and instructions (`SKILL.md` and `coach-instructions.md.j2`, both languages, kept in step by the test)
A section "Body data" with these rules:
- The body block of the brief is one more input: weight trend and composition in the daily check-in when a flag is
  raised, always in `week` and `race`. Single impedance readings are not interpreted; the 28-day comparison is.
- **Recording.** When the athlete states a weigh-in, or when you read one from the scale's account, call
  `log_weigh_ins` with the values exactly as shown: never estimate, never fill a missing measure. Then say what was
  recorded in one line.
- **`/coach weigh` (Claude Code) / "registra la pesata" (Desktop).** If you have a browser tool and the athlete's
  Withings session is open, read the latest measurements there and record the ones newer than `body_log.last`
  (`get_sync_status`). If you cannot browse, ask the athlete for the numbers. garmin-coach itself never contacts
  Withings.
- **`/coach sync`** also does the `weigh` step when a browser tool is available, after the Garmin refresh.
- **Rebuilding the history** ("ricarica tutte le pesate"): read the whole measurement history on the website,
  oldest first, and send it with `log_weigh_ins` in batches of at most 200; it is safe to repeat.
- Body values never go into the coaching state or the coach notes.
- If the tool answers that an entry is out of range, re-read the page: do not adjust the number to make it pass.

`tests/test_context.py::test_coach_instructions_mirror_the_skill` is extended with `log_weigh_ins` and the reply
fields named above.

---

## 8. Dashboard

A card "Peso e composizione" in the "Salute e recupero" section (`dashboard/data.py` → `body_block(ctx)`, page
script, table view like every other chart): weight as points with the trend as a line (scoped by the period
selector); fat % and muscle mass as 28-day rolling means from morning weigh-ins; a small table (now, 28 days ago,
90 days ago, a year ago) for weight, fat %, fat mass, fat-free mass, muscle mass, watts per kilo.

Findings (`insights.py`), each quoting its numbers and the number of weigh-ins behind it:
- **watch**: fast loss; lean share of a loss; last weigh-in older than 10 days when the target event is within 8 weeks.
- **strong**: watts per kilo up by 2 % or more over 90 days with FTP unchanged or higher; fat mass down by ≥ 0.5 kg
  over 28 days with fat-free mass stable (within ±0.3 kg).
- **patterns** ("Lo sapevi?"): weight the morning after the hardest 20 % of training days against the mornings
  after rest days (last 365 days, at least 8 cases each).

`docs/DASHBOARD.md` gets the definitions. The page stays self-contained; the embedded text is still inserted with
`textContent`.

---

## 9. Optional: FIT export for a manual import into Garmin Connect

`garmin-coach body export-fit [--since DATE] [--out DIR]` writes FIT files of type `weight` with one `weight_scale`
message per weigh-in, built with `garmin_fit_sdk.Encoder` (already a dependency; `tests/fitgen.py` shows the
encoder in use). Field map: `weight_kg → weight`, `fat_pct → percent_fat`, `water_pct → percent_hydration`,
`muscle_mass_kg → muscle_mass`, `bone_mass_kg → bone_mass`, `visceral_fat → visceral_fat_rating`,
`bmr_kcal → basal_met`, `bmi → bmi`; `timestamp` from date and time in the machine's time zone (noon when the time
is empty). There is no field for fat-free mass.

The owner uploads the files by hand on Garmin Connect's import page. **garmin-coach generates files; it never
uploads them** (hard rule 2 unchanged). Before building the command, verify by hand with one file that the import
page accepts a weight file and shows the composition (§10 Q4), and whether one file may hold several weigh-ins.
The five weight-only weigh-ins already in Garmin would be duplicated by an export of the same days: the command
prints that warning and `--since` defaults to the day after the last Garmin weigh-in in the cache.

---

## 10. Open questions (answers go to DECISIONS.md)
1. ~~Does the Garmin weight path work?~~ **Yes** (2026-12-08, D-014/D-030 amended): `weight.all` answers, values
   are grams, five weigh-ins with weight and BMI only (every composition field is null).
2. ~~Does Withings offer the export?~~ **Yes, free**: see §3 for the file and its header.
3. Which measures does the Withings website show for a Body Fit weigh-in, and with which units and precision?
   Is the time shown to the minute? *Partly answered by the export: weight, fat mass, bone, muscle and hydration in
   kg with two decimals, time to the second. The website may show more (fat %, BMI): to check on the Mac.*
4. Does Garmin Connect's import page accept a FIT weight file, show the composition, and accept several
   `weight_scale` messages in one file?
5. Is `os.replace` onto a Google Drive folder atomic on both machines (already open in D-088)?

---

## 11. Phases and acceptance criteria

### Phase 7.0 — Checks with the owner (no code, or a few lines)
1. Q1: `garmin-coach sync --tier C --force`, then inspect the `weight` table against the five weigh-ins the owner
   entered. If `weight.all` is still marked rejected, delete its `endpoint_cap` row and run a backfill of a short
   window. Fix `normalize/weight.py` if the units are wrong; record the answer under D-014 / D-030.
2. Q2 and Q3: the owner requests the Withings export and sends back only the header line and one invented row in
   the same format; the owner (or the assistant on the Mac) lists the measures the website shows for one weigh-in.

**Accept:** the five Garmin weigh-ins appear in `get_weight` with correct kilograms; Q1–Q3 are answered in
DECISIONS.md. **Done 2026-12-08** (Q3 partly, see §10).

### Phase 7.1a — The log: read, merge, write
`body.py` (row model, tolerant load of §2.2, merge of §2.3, `add_rows` of §2.4 with lock, local backup and atomic
write), `settings.py` (`PROFILE_FILES`, `BodySettings`), `athlete.load_inputs` (`Inputs.body`), the CLI commands
`body show` and `body add`, `config/body-log.example.csv`, `.gitignore` (`body-log.csv` and `body-log*.csv`).

Tests (`tests/test_body.py`): round trip; loading never raises (missing file, empty file, BOM, `;` with decimal
commas, `DD/MM/YYYY`, shuffled and unknown columns, a broken row kept verbatim on rewrite); every range limit;
the merge cases of §2.3 including time-less rows and the `changes` report; idempotent replay; unchanged input does
not rewrite the file nor create a backup; atomic write leaves no `.tmp`; unreachable shared folder refuses the
write and creates nothing; `profile link` copies the file and a conflict copy is reported, a `.bak-` backup is not;
two concurrent `add_rows` (threads) lose no row.

**Accept:** `garmin-coach body add 2026-12-08 72.4 --time 07:12 --fat-pct 12.1` then `body show` prints the row;
running it twice reports `unchanged`; `git status` stays clean; ruff, mypy and pytest green.
**Done 2026-12-08.** Implementation notes for the next phases: the row is a dataclass, not a pydantic model
(`make_row` validates by hand, so every error names its column, and 4 000 rows load fast); an empty `source` in a
hand-typed row is read as `manual`; a row with more cells than the header (an unquoted comma in the note) keeps the
surplus in its last column instead of being rejected; a header without `date`/`weight_kg`, or a file that is not
UTF-8, makes the log unreadable and `add_rows` refuses to overwrite it; backup rotation is already in (§2.4), only its
CLI (`restore`) is left to 7.1b. The acceptance commands were run with `GARMIN_COACH_HOME` set to a temporary folder,
so that no test weigh-in reached the owner's shared profile: do the same in every phase.

### Phase 7.1b — The log: import, restore, housekeeping
`body import` (own format, Withings export, `--from-garmin`, `--dry-run`, `--skip-invalid`), `body remove`,
`body restore`, backup rotation, the `doctor` check and the `status` block, the README table of personal files.

Tests: all-or-nothing import; the Withings-export parser on a synthetic file (updated after Q2) and the refusal of
`lb` / `st` headers; import of a conflict copy merges by union; `--from-garmin` fills only days without a log row;
backup rotation keeps the newest N; `restore` of a named and of the latest backup; `doctor` and `status` with no
file, a valid file and a file with problems.

**Accept:** `body import` of the same file twice adds nothing the second time; deleting `body-log.csv` and running
`body restore` brings it back; `doctor` reports rows, first and last date.
**Done 2026-12-08**, accepted on the owner's real `weight.csv` in a temporary `GARMIN_COACH_HOME` (114 weigh-ins
2021-04-22 .. 2026-12-08, 3 with composition, 6 without a time; re-import unchanged; restore after deletion).
Notes for 7.2: the two amendments above (§2.3 rule 2, §2.4 backups) came from that real file; `status --json` and
`build_status` already carry the `body_log` block (`body.summary`), so `get_sync_status` has it without further
work; `--from-garmin` turns Garmin's GMT timestamp into local time, and a 9 kg-style broken Garmin reading is
reported as invalid, not imported.

### Phase 7.2 — Metrics and packs
`metrics/body.py`, the accessor, `ContextPack.body`, the three templates, `get_weight`, `get_daily_brief`,
`get_sync_status`, the knowledge resource, `docs/METRICS.md`, `docs/BODY.md`.

Tests: known smoothing and slope results on synthetic series; gaps; the morning rule; the outlier guard; minimum
sample rules; each flag raised and not raised; source precedence (log over Garmin over `athlete.yaml`); brief
without body data has no section; golden brief with body data; daily budget with a full state and a body block;
past-date brief; `context show daily --offline` still under 1 s with a 4 000-row log.

**Accept:** with a log of real weigh-ins the brief shows last weigh-in, trend and slope; with an empty log and the
five Garmin weigh-ins it shows those, labelled Garmin; `sync` makes no extra call because of the body log.
**Done 2026-12-08.** Accepted on the owner's real `weight.csv` in a temporary `GARMIN_COACH_HOME` (empty cache): the
brief shows the last weigh-in with its measures and the trend, the athlete pack the trend weight, the 28-day pack
the weekly table. No slope yet: the export has two weigh-ins in the last 28 days (the slope needs 8 over 14 days),
so it appears once the owner weighs regularly. The Garmin case is covered by the fake client's weekly weigh-ins
(golden brief) and by `test_brief_with_garmin_weigh_ins_only`; it was not run on the owner's cache. The accessor reads
the cache only, and `get_weight` skips the gate with the log as source (fake call count 0), so no sync call depends
on the log. Notes for the next phases:
- The real data changed two rules: the outlier reference (D-098) and the fluid-swing flag, which now compares two
  **morning** weigh-ins only (the owner's first afternoon reading followed by a morning one was 1.2 kg apart).
- `pack.body` is the JSON of `get_daily_brief`'s `body` key and of the template; `get_weight`'s `summary` is the same
  block without `weeks`. `metrics/body.summarize` takes the rows of one source and an "as of" day; the dashboard
  (7.4) should call it too rather than reading `inputs.athlete.weight_kg`.
- The brief shows fat % when the scale gives it, else fat mass in kg (Withings' export gives kg).
- The daily budget is 3 700 (D-062 extended); the body section measures ~90 tokens with every line present (cap 150, tested).
- D-094..D-098 record the decisions of §12 except the FIT export (7.5).

### Phase 7.3 — Recording from the chat
`log_weigh_ins`, server registration and description, `SKILL.md`, `coach-instructions.md.j2` (both languages), the
extended mirror test, README ("Peso e composizione" section: how to record, how to rebuild, where the file is).

Tests (`tests/test_mcp_tools.py`): valid batch; one invalid entry writes nothing and names it; more than the
maximum is refused; merge reported as `updated`; unreachable profile folder; concurrent calls; no Garmin call is
made (fake client call count).

**Done 2026-12-08**, except the live acceptance below, which is the owner's. As built (D-099), where it differs from
§7.1:
- An invalid batch answers `{"error", "invalid": [{"index", "field", "reason"}]}`. A `source` key inside an entry and
  a call `source` other than `manual` / `withings` are refused.
- `rows` carries each row's `status` and `changes`, updated rows first, capped at 20 with `rows_more` and a `note`
  (a replayed history can update a hundred rows: the replaced values must not fall off the list).
- `last_weigh_in` is the newest weigh-in of the log after the write, not the last entry of the call.
- The answer is a plain dict like the other write tools, not `_reply`: a missing Garmin key must not add `error` to
  a write that succeeded.
- The instructions pack grew by ~280 tokens (test limit 1 800 → 2 100). The mirror test now also finds tools named
  `log_*` / `open_*` and checks that every reply field it lists is in the skill too.

A review of 7.2 and 7.3 on the same day corrected three things committed with 7.2 (be6f556): the brief's "last
weigh-in" is again the newest row as recorded (the trends keep using the accepted morning representatives, and the
"old weigh-in" flag is raised on the last accepted day, `trend_date`); a log without a valid row is again not a
source, so Garmin's weigh-ins still answer and the log's problems are reported beside them; mypy is clean again.

Notes for 7.4: `metrics/body.summarize(rows, as_of)` has `last` (newest row), `trend_date` (last accepted day) and,
with `include_flags=True`, the Italian flag sentences; `body.weigh_ins(conn, inputs)` returns `(rows, source)`.

**Accept (live, owner), still to do:** in Claude on the Mac, "registra la pesata di stamattina" records today's weigh-in read
from the Withings website; the same request again reports `unchanged`; "ricarica tutte le pesate" rebuilds a
deleted log; on the Windows machine, after the folder synced, `/coach` quotes the new weigh-in.

### Phase 7.4 — Dashboard
§8, `docs/DASHBOARD.md`, tests in `tests/test_dashboard.py` (payload with and without body data, findings on
synthetic payloads, the page script still passes `node --check`, no external resource).

**Done 2026-12-08**, except the live acceptance below, which is the owner's. As built (D-100, `docs/DASHBOARD.md`),
where it differs from §8:
- The payload's `body` block (`data.body_block`) holds the packs' own `summary` (`metrics/body.summarize`, so the
  card and the brief cannot disagree), a `series` with one entry per day with a weigh-in (three years, like the
  other charts), the four-date `table` and `n`, the counts behind the findings. `health.weight`, the line that
  quoted `athlete.yaml`, is gone: with only that weight there is no card, and «I tuoi valori» has one line.
- Watts per kilo use **today's FTP** in every column (`athlete.yaml` has no FTP history); the finding needs
  `ftp_date` outside the 90 days and is silent while the fast-loss or the lean-share item is raised.
- A column of the table is empty when no weigh-in was accepted in the 10 days before its date (the flag's limit); the composition rows
  are the 28-day means of morning weigh-ins of METRICS.md (8 values at least), not single readings.
- The weight pattern compares the morning after a hard day (and after a rest day) with the mean of the morning
  weights of the week up to that day, at least 3 of them: a difference against the athlete's own week, like the HRV
  one. Days before Garmin's history are not rest days.
- `metrics/body.py` gained `trend_series` and `measure_means` (one pass each); `trend` and `composition` use them.
- The page is not rebuilt by `log_weigh_ins`: a new weigh-in shows at the next `dashboard` / `open_dashboard` call
  or after a sync that stored new data (`dashboard.auto_update`, once the page exists).
- An independent review (another model, fresh context) found 13 points, all corrected before the commit: D-100 (h).

**Accept (live, owner), still to do:** the dashboard shows the card with a real log and no card (and no error)
without body data.

### Phase 7.4b — Notes on weigh-ins (asked by the owner on 2026-12-09)
The owner weighed almost a kilo more one morning after a pizza the evening before, and wants the reason kept with
the weigh-in (also: clothed or not, before or after the toilet). The `note` column exists since 7.1a (120
characters, accepted by `body add --note`, `log_weigh_ins` and the Withings export's comments) but nothing reads it.
This phase makes it work; it adds no column.

Decisions (D-101):
- **Free text, no fixed fields.** "Clothed" and "toilet" as columns would have to be dictated at every weigh-in and
  Withings does not give them. The athlete's usual conditions are a coach note, written once ("mi peso al mattino,
  dopo il bagno, senza vestiti"); the weigh-in's `note` records only what was different that day.
- **A note never excludes a weigh-in from the trends.** A kilo of water after a pizza moves the trend by about a
  seventh of it, and the outlier guard already covers 3 %. A manual "do not count this" would become a way to drop
  the numbers one does not like.
- **Adding a note to a weigh-in already in the log** is a `log_weigh_ins` call with the same date, time and weight
  plus `note` (§2.3: same key → merge, reported as `updated` with `changes.note`). Amendment to §2.3: a merge that
  changes only the note keeps the stored `source` (a note dictated in the chat does not turn a Withings reading
  into a manual one). A note cannot be cleared from the chat (an empty value keeps the stored one): edit the file.

What to build:
1. *(Redefined after the review: see "As built" below.)* `metrics/body.py`: `summarize` gains `unexplained` — when the last accepted representative weigh-in is of today
   or yesterday, has no note and differs from the trend as of the previous accepted day by at least
   `NOTE_ASK_PCT` (1.0 % of body weight): `{date, weight_kg, delta_kg, pct}`. The fluid-swing flag quotes the note
   of the newer weigh-in when it has one. No change to any other metric.
2. Daily brief: the last weigh-in's note after its measures; one line when `unexplained` is there (the deviation,
   "senza nota"). The section's token cap is re-measured and stated in the test.
3. Skill and instructions (both languages, mirror test): when the brief has `unexplained`, ask once what was
   different (dinner, salt, alcohol, clothes, time, toilet, travel) and record the answer as the weigh-in's `note`
   with `log_weigh_ins`; when recording a weigh-in the athlete comments on, put the comment in `note`; the usual
   conditions go to the coach notes, once. A note is context for reading one weigh-in, never a reason to drop it.
   The instructions' token limit is re-measured: tighten the existing text first, raise the limit only if needed.
4. Dashboard: `body.series.note` (the note of each day's representative weigh-in, or null); the weight chart's
   tooltip and table view show it.
5. `body.py::_merge`: the source rule above.
6. Documents: `docs/BODY.md`, `docs/METRICS.md`, `docs/DASHBOARD.md`, README («Peso e composizione»), D-101.

Tests: `unexplained` raised / not raised (note present, under the threshold, older than yesterday, excluded
reading, first weigh-in); the flag with a note; the brief with a note and with `unexplained`; the budget; a
note-only merge keeps the source and reports `changes.note`; `log_weigh_ins` adding a note to an existing weigh-in;
the mirror test's tokens; the payload's `series.note` and the page (tests/dom_stub.js) showing it.

Work split, as in 7.4 (two agents on disjoint files, one fixed contract, nobody commits; then a review by a separate
agent on another model with a fresh context, and the fixes before the commit):
- agent A: `metrics/body.py`, `body.py`, the brief template and builder, the skill, the instructions, their tests,
  the documents except DASHBOARD.md;
- agent B: `dashboard/data.py` (`series.note`), `dashboard/page.html`, `tests/dom_stub.js`, the dashboard tests,
  `docs/DASHBOARD.md`.
Contract between them: `summary.last.note` (already there), `summary.unexplained` as above, `series.note` aligned
with `series.dates`.

**Done 2026-12-09**, except the live acceptance below, which is the owner's. As built (D-101):
- `unexplained` (docs/METRICS.md) is about **this morning's** weigh-in of the **body log**: no note, at least 1.2 %
  from the median of the last three mornings of the week before and at least twice the athlete's own usual
  deviation. Not the plan's "today or yesterday, 1.0 % from the trend, any source": see D-101 (f).
- The brief: `Nota: «…»` after the last weigh-in's measures; one line `Pesata del gg/mm hh:mm senza nota: … kg,
  ±x kg (±y%) rispetto alle pesate delle mattine prima (mediana z kg).` The section's cap went from 150 to 180
  tokens; the daily budget of 3 700 holds with the worst case and the coaching state near its cap.
- The coach adds the note by sending back the `date`, `time` and `weight_kg` of `unexplained` exactly as they are:
  §2.3 rule 1 updates that row, which comes back `updated` with only `changes.note` and its source unchanged. If
  other values changed the coach sends the old ones back; if the row comes back `added` the athlete removes it.
  Only weigh-ins of the body log carry a note.
- Dashboard (`docs/DASHBOARD.md`): `series.note`; on the card the newest weigh-in's note with its time and the
  `unexplained` line; a dark core on the points of the noted days with the legend entry «Con nota»; the note in the
  weight chart's tooltip and in a «Nota» column of its table view. `tests/dom_stub.js` now walks the tooltip with
  the keyboard.
- An independent review (another model, fresh context) found 13 points, the two serious ones in the round trip of
  the note (a Garmin source, a note landing on the wrong weigh-in), and a second round five more: all corrected
  before the commit, D-101 (f) and (g).
- Skill and instructions: one rule (section "Body data" / «Peso e composizione»); the instructions' limit went from
  2 100 to 2 500 tokens (Italian about 2 400, with the rule on how the coach answers, D-102). The owner prefers
  complete rules to a tight budget.
- `log_weigh_ins`' description says how to add a note to a weigh-in already recorded.

**Accept (live, owner), still to do:** a weigh-in recorded with "ieri sera pizza" shows the note in the next brief
and on the chart; a weigh-in a kilo above the trend without a note makes the coach ask, and the answer lands in the
log.

### Phase 7.5 — Optional: FIT export (§9), after Q4.

At the end: fold this document into `docs/BODY.md`, update PLAN.md (§4 layout, §5.1 locations, §9 tools, §11 owner
inputs, §12 phases) and the README status table, then delete `PLAN-BODY.md`.

---

## 12. Decisions to record in DECISIONS.md when implementing (next free numbers, from D-094)
- **Body data lives in a profile file, not in Withings, Garmin or the cache** (§1.2.1, with the three rejections and
  their reasons, including the Withings+ cutoff and the read-only Personal API).
- **No table, no migration: the file is parsed on demand** (§1.2.2); the `weight` table stays Garmin-only.
- **CSV with keyed rows and merge-by-union** instead of YAML or FIT (§1.2.3, §2.3); tolerant reading because the
  owner may edit it in a spreadsheet.
- **The program never contacts Withings; the assistant's browser does** (§1.2.4): what the tool validates, and that
  misread values are bounded by ranges, the outlier guard and hand correction.
- **One source at a time for weight** (§1.2.5): log, else Garmin, else `athlete.yaml`.
- **The body log is outside the metrics fingerprint** (D-065 extended).
- **FIT export generates, never uploads** (§9), if Phase 7.5 is built.
- The answers to §10.
