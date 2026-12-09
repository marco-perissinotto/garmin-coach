# Body log

Weight and body composition live in `body-log.csv`, one row per weigh-in, in the profile folder: `<app data>/config/`,
or the folder set with `garmin-coach profile link`, shared between machines with the other personal files (D-094).
garmin-coach never contacts Withings: the assistant reads the scale's website in the chat, or the athlete imports
Withings' data export. Formulas are in `docs/METRICS.md`, the page in `docs/DASHBOARD.md`, the decisions in
`docs/DECISIONS.md` (D-094 .. D-103). This document is the reference for the log: its stable sections are
**Format**, **Merge**, **Writing**, **Imports**, **Deferred: FIT export** and **Known limits**; the comments of the
code point to them.

Design in one paragraph. One home for body data: the file, not Withings (no free API for this account), not Garmin
(the Personal API is read-only), not the SQLite cache (per machine, rebuilt from Garmin's payloads). No table and no
migration: the file is small (ten years are under 4 000 rows), parsed when needed like `athlete.yaml`, once per pack
(`athlete.load_inputs` puts it in `Inputs.body`, so every consumer reads the `Inputs` it already has). A text file,
not FIT files: a wrong reading is corrected in an editor, and rows are keyed, so two copies of the file (a sync
conflict, a backup, an import) merge by union. One source at a time for weight (D-097). The log is outside the
metrics fingerprint (D-096): `metrics_daily` does not depend on it and the packs are rendered on demand.

## Format

`body-log.csv` in `Paths.config_dir`, listed in `settings.PROFILE_FILES`, so `profile link` / `unlink` copy it and
`profile.conflict_copies` reports its conflict copies (a `.bak-` backup is never taken for one). Optional: no file
means "no body data yet", never a problem. Written by garmin-coach as UTF-8, LF line endings, comma separator, dot
decimals, header on the first line, no comment lines, rows sorted by `date` then `time` (both time forms sort
correctly as text: "07:00" < "07:00:10" < "07:01"), with the `csv` module (minimal quoting).

`date,time,weight_kg,fat_pct,fat_mass_kg,muscle_mass_kg,bone_mass_kg,water_pct,bmi,visceral_fat,bmr_kcal,heart_rate_bpm,source,note`

| Column | Unit / format | Required | Accepted range | Notes |
|---|---|---|---|---|
| `date` | `YYYY-MM-DD`, the local day shown by the scale's account | yes | not in the future (an input rule, see below) | `DD/MM/YYYY` is read too, day first |
| `time` | `HH:MM` or `HH:MM:SS`, local wall clock | no | | empty when unknown (a dictated weight); stored as given (below) |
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
| `source` | `withings`, `withings-export`, `manual`, `garmin` | yes | | where the row came from: `withings` is read from the Withings website in the chat, `withings-export` is Withings' data export, `manual` is typed or dictated, `garmin` is copied from the cache |
| `note` | free text, at most 120 characters | no | | whitespace-collapsed and passed through `secrets.redact` (D-101) |

Values are stored **as given**: nothing derived is written. Derived on load: `fat_mass_kg` from `fat_pct` (and the
reverse) when only one is present, `fat_free_mass_kg = weight − fat mass`. Numbers are written with at most two
decimals (`weight_kg`, masses), one decimal (percentages, BMI, visceral fat) or none (`bmr_kcal`, `heart_rate_bpm`).

**Time.** `BodyRow.time` is `None`, `"HH:MM"` or `"HH:MM:SS"`, kept as the source gives it: seconds only when the
source gives them, `:00` kept (the Withings export's `07:31:00` stays `07:31:00`; the Garmin import writes
`HH:MM:SS`; the chat and `body add` write what they are given). Withings' `00:00:00` means "no time". Error text: "must
be a time as HH:MM or HH:MM:SS".

**Dates in the future.** The check "not after today" is an input rule only: `body add`, `log_weigh_ins` and the
Withings export refuse a date after today. A stored row dated tomorrow is a normal row (the other machine may be a time
zone ahead); only rows dated after tomorrow are reported. A copy of the log imported with `body import` accepts rows
up to tomorrow for the same reason.

**Tolerant reading** (the athlete may edit the file by hand, or open it in a spreadsheet). Loading **never raises**.
- Encoding: UTF-8 (a BOM is accepted), else Windows-1252, the encoding of Excel's plain «CSV» on Windows. In that case
  the problem line is `body-log.csv non è in UTF-8 (letto come Windows-1252, il «CSV» di Excel): sarà salvato in
  UTF-8 alla prossima scrittura`, and the next write saves the file as UTF-8 (the copy of the original bytes is the
  undo copy). If neither decodes, the file is `non leggibile: non è testo UTF-8; salvarlo dal foglio di calcolo come
  «CSV UTF-8»` and is never overwritten. Import files use the same fallback; the knowledge resource never raises on a
  non-UTF-8 file.
- Delimiter sniffed between `,` and `;` on the first line. Decimal comma accepted when the delimiter is `;` or the
  value is quoted. Dates as `YYYY-MM-DD` or `DD/MM/YYYY` (`12/8/2026` is the 12th of August). Times as `HH:MM` or
  `HH:MM:SS`. An empty `source` in a hand-typed row is read as `manual`.
- Columns are matched by header name, case-insensitive, in any order. **Unknown columns are preserved**: read as text
  and written back unchanged, after the known ones. A header without `date` or `weight_kg`, with a repeated or empty
  name, or a file that is not valid CSV, is reported and the file is never overwritten.
- A row that cannot be parsed, or whose values break a range, is skipped and reported as one problem line
  (`body-log.csv: riga 12 non valida (weight_kg: …)`), at most five lines plus a count. Skipped rows are **kept
  verbatim on rewrite** (appended after the valid rows, in their original order), so a save never deletes what a human
  typed. A row with fewer cells than columns is padded with empty cells.
- A row with **more cells than columns** is accepted only when the last header column is `note`, the `source` cell
  holds a valid source and the rest validates: the extra cells are an unquoted comma inside the note and are joined
  back. Otherwise the row is reported (`riga N non valida (cells: 15 cells for 14 columns: quote a value that holds a
  comma, or use ; as the separator)`) and kept exactly as typed.
- A missing file is no data and no problem; an unreachable shared folder is reported once by the existing profile
  problem (D-087), not again here.

## Merge

A weigh-in is identified by `(date, time)`, `time` possibly empty. The log is indexed by date once per `add_rows`
call. Adding a row `n`:

1. **Same key** (same date and time) → merge into the existing row.
1b. **The same reading stored with or without seconds (migration rule)** → merge. A stored row of the **same source**
   is in the same minute and has the same weight (precision rule included), and exactly one of the two times has
   seconds. The time with seconds is the one kept. A stored `HH:MM` takes the incoming `HH:MM:SS`: the row is
   reported `updated` with `changes.time` only, once, and the next replay is all `unchanged`. A stored `HH:MM:SS`
   stays as it is: an incoming `HH:MM` is `unchanged` when nothing else differs. When several rows qualify, the
   candidate order of rule 2 is used.
2. **Same weigh-in under another key** → also a merge. The dates are equal, the weights differ by at most 0.05 kg, and
   either one of the two times is empty, or the two rows come from different sources and their times are at most 2
   minutes apart (minutes, seconds ignored). Two timed readings of one source are two weigh-ins: stepping on the scale
   twice in a row gives two rows in Withings' export (93 seconds and 0.03 kg apart in the owner's), and only the same
   reading arriving by two paths (the chat and the export) can carry slightly different times. **Among several
   candidates:** exact weight first, then the smallest time difference in seconds (a row without a time ranks after
   every timed one), then the smallest weight difference.
3. Otherwise → a new row.

**Within one batch** (one `add_rows` call: one import, one `log_weigh_ins` call), a stored row already matched by an
incoming row through the migration rule or rule 2 is not a candidate (migration or rule 2) for another incoming row
of the same batch with a different time: two rows of one batch with different times are two weigh-ins. Rule 1 is
unaffected, and an incoming row without a time can still merge.

**What a merge does.** Each non-empty value of `n` replaces the stored one; empty values keep the stored ones.
- *Time:* an empty stored time is filled; within the same minute the time that has seconds wins; otherwise the earlier
  time.
- *Precision:* an incoming measure given with fewer decimals than the log writes (but at least one) is "the same
  reading" when it equals the stored value correctly rounded to those decimals, half away from zero (stored 72.43:
  "72.4" is unchanged; stored 72.45: "72.5" is unchanged and "72.4" is a correction). The more precise value stays,
  whatever the order. A whole number ("72") is always a correction. `BodyRow.decimals` remembers how many decimals
  each measure was given with.
- *Source:* the `source` alone is not a change (the same weigh-in recorded from the chat and found again in the export
  stays `unchanged`). It follows the incoming row only when a measure or an unknown column changes; a change of the
  note or of the time alone keeps the stored source (D-101: a reason dictated in the chat does not turn a reading of
  the scale into a manual one).
- *Report:* each row is `added`, `updated` (something changed) or `unchanged`. **An `updated` row lists every value it
  replaced** (`changes: {"weight_kg": [74.2, 72.4]}`, old then new), so an overwrite is never silent: a same-key row
  with a different weight is a correction (a re-read, "it was 72.4, not 74.2"), and the caller sees it. Two real
  weigh-ins of the same day must therefore carry their times. Adding is idempotent: replaying the same history twice
  changes nothing, and a later reading that carries more measures completes the earlier one.
- *Fill-only* (the import of a copy of the log, below): only empty stored values are filled; a differing value is left
  as stored and returned as a conflict (`kept weight_kg 72.4, the file says 74.2`); the source never changes.

## Writing

One function, `body.add_rows(paths, rows, now, …) -> AddResult`, used by the tool, the CLI and the importers:

- **Lock.** Readers of the same process wait on a re-entrant thread lock (a reader holding the file open makes the
  writer's replace fail on Windows). Writers also take a `filelock` on `<app data>/body-log.lock` (app data, not the
  shared folder), for up to `LOCK_TIMEOUT_S` = 15 s, then fail with "is being written by another process: retry".
  The file is re-read under the lock and merged. A multi-process test covers the file lock.
- **Nothing changed → nothing written** (no file touch, no backup), unless the file must be re-encoded as UTF-8.
- **Atomic replace.** `body-log.csv.tmp` next to the target, then `os.replace` (same pattern and caveat as
  `state.save_state`, D-088). The replace is retried on `PermissionError` with exponential backoff, 0.016 s doubling
  over 8 attempts, about 2 s (D-095).
- **Backups.** `<app data>/backups/body-log.bak-YYYYMMDD-HHMMSSZ[-N].csv`, local (never in the shared folder), the time
  in **UTC**; `-N` numbers copies made in the same second. The `.bak-` form is the one `profile.unlink` already uses.
  Older names without the `Z` are still read, as local time of this machine. Copies are ordered by (UTC instant,
  number) and a new copy is never stamped before the newest existing one (a clock that went back, an old local-time
  name that reads later). The newest copy is always the log's last state, and the version being replaced is copied
  first too, unless it already is the newest copy (a hand edit, the other machine): that copy undoes the write.
  **Kept:** the newest `body.backups` copies (default 20), plus the last copy of each of the previous 30 local days
  that has one (`DAILY_BACKUP_DAYS`), plus the copy that undoes the current write. If the copy of the version being
  replaced cannot be saved, nothing is written.
- **The folder** comes from `Paths.writable_config_dir()`: a linked folder that is not reachable raises
  `ProfileUnavailable` and nothing is written (D-087). A file that cannot be read (header, encoding) is never
  overwritten.
- **Removing and restoring.** `garmin-coach body remove DATE [TIME] [--all]` (same lock, backup and atomic write;
  `HH:MM` also finds a row stored with seconds in that minute; several matches are an error that lists them, `--all`
  removes every row with that key, or without a time every weigh-in of the day). `garmin-coach body restore` without a
  name puts back the newest copy whose content differs from the current log: after any garmin-coach write that is
  the state before the write, and a second `restore` undoes the first (the current file is backed up first). When every
  copy equals the log it exits 1 and says there is nothing earlier. `restore NAME` puts back a given copy and
  `restore --list` lists them. `body remove`, `body import` and `restore` print `undo with: garmin-coach body restore
  <copy>`. **There is no MCP tool that deletes or restores**, and the coach never runs `body remove` or `body
  restore`: it tells the athlete the command (D-099).

## Imports

Every path below ends in `body.add_rows`, so all of them are idempotent and can be combined. The log must be
recoverable when it is empty, lost or incomplete.

| From | How | Carries |
|---|---|---|
| The other machine | nothing to do: the file arrives with the shared profile folder | everything |
| A sync conflict copy, an old copy, a local backup | `garmin-coach body import <file>` (the log's own format) or `body restore [--list] [NAME]` | everything |
| Withings, whole history, through the assistant | the assistant reads the measurement history on the website and replays it with `log_weigh_ins` in batches of at most 200 | what the website shows |
| Withings' account export (free) | `garmin-coach body import weight.csv` | weight, fat mass, bone mass, muscle mass, hydration |
| Garmin | `garmin-coach body import --from-garmin` | weight, BMI and the composition Garmin has, for days the log lacks |
| A spreadsheet of the owner | `garmin-coach body import <file.csv>` with the log's column names | whatever columns it has |

`body import` detects the format from the header. `--dry-run` prints the same report and writes nothing; imports are
all or nothing for the file (a file with invalid rows is refused, exit 1, unless `--skip-invalid`). Messages are in
English (`line N not valid (field: reason)`); the Italian `riga N non valida` stays in the log's own problem lines.

**A body-log-format file** (a conflict copy, a backup, the other machine's file) is **fill-only** by default: new
weigh-ins are added, empty values of existing rows are filled, a differing value is kept as stored and listed
(`kept weight_kg 72.4, the file says 74.2`, at most 20 weigh-ins), the source never changes. `--overwrite` applies the
file's values (changes are reported old → new); it is refused with exit 2 on the Withings export and on
`--from-garmin`. When weigh-ins are added from a copy the output warns that weigh-ins removed on purpose may have come
back (see Known limits).

**Withings' export (verified on the owner's account, 2026-12-08).** A zip with one CSV per data type; the weigh-ins
are in `weight.csv`, comma-separated, UTF-8, newest first, header in the account's language:
`Data,"Peso (kg)","Massa grassa (kg)","Massa ossea (kg)","Massa muscolare (kg)","Idratazione (kg)",Commenti`
(the export's `README.txt` gives the English names `Weight`, `Fat mass`, `Bone mass`, `Muscle mass`, `Hydration`,
all in kg). `Data` is `"YYYY-MM-DD HH:MM:SS"`, local time; decimals use a dot; an empty cell is a measure not taken.
- The columns are recognised by name (Italian and English) and, failing that, by position (seven columns with a unit
  in the five measure headers). A mass column with a unit other than kg (`lb`, `st`) is refused with a clear message
  rather than guessed; units are checked only on the mass columns that are read.
- Mapping: weight → `weight_kg`, fat mass → `fat_mass_kg`, bone → `bone_mass_kg`, muscle → `muscle_mass_kg`,
  hydration (kg) → `water_pct = hydration / weight × 100`, comment → `note`, `source = withings-export`, the time as
  given with its seconds. A time at exactly `00:00:00` is an old entry without a time and is imported with an empty
  `time`. The export carries no fat %, BMI, visceral fat, BMR or heart rate.
- `water_kg` is an input-only key (`log_weigh_ins`, `body add --water-kg`): converted to `water_pct` with the same
  formula and rounding as the export's hydration, never stored, so a weigh-in recorded from the chat and found again
  in the export is `unchanged`. It must be above 0 and below the weight, the result inside the `water_pct` range, and
  it is refused together with `water_pct`.
- A comment over 120 characters is cut (119 characters + "…") and the import warns with the line number.
- The import updates the weigh-ins it holds (it is not fill-only).

**Garmin** (`--from-garmin`). Copies the rows of the cache's `weight` table for days that have **no** log row
(`source = garmin`; the check is repeated under the lock, so a weigh-in written meanwhile gets no duplicate): grams
become kilograms, and Garmin's GMT timestamp becomes local time `HH:MM:SS` (left out when it falls on another day than
Garmin's own date: the weigh-in keeps its day, not a wrong time). A reading that breaks the ranges (a 9 kg-style
broken one) is reported as invalid, not imported. It only reads the local cache: never a Garmin call. A 4 000-row
import and its replay take about half a second.

## Filling it

| How | Command |
|---|---|
| One weigh-in | `garmin-coach body add 2026-12-08 72.4 --time 07:12 --fat-pct 12.1` (`--time` takes `HH:MM` or `HH:MM:SS`; `--note`, `--source`) |
| Withings' export (`weight.csv` of the account data export, free) | `garmin-coach body import weight.csv` (`--dry-run` first to see what changes) |
| A copy of the log (a conflict copy, a backup, another machine's file) | `garmin-coach body import "body-log (1).csv"` (fill-only; `--overwrite` to take its values) |
| The weigh-ins already in the Garmin cache, for the days the log lacks | `garmin-coach body import --from-garmin` |
| From the chat | the coach calls `log_weigh_ins`: "registra la pesata", `/coach weigh` (below) |

`garmin-coach body show [--days N] [--json]` lists the rows (a `note` column when a listed row has one; `--json` exits
1 when the folder is unreachable). `body remove` and `body restore` are described under Writing.

**The first weigh-in with Garmin as source.** While the log is empty, Garmin's weigh-ins answer. The first row written
to the log makes the log the source of every trend and replaces Garmin's history: before recording the first
weigh-in, run `garmin-coach body import --from-garmin` (the coach tells the athlete so).

## Recording from the chat

`log_weigh_ins(entries, source="manual")` is the third MCP tool that writes, like the other two only to a local
profile file. It never contacts Garmin or Withings and its answer has no `freshness` (a plain dict like the other write
tools: a missing Garmin key must not add `error` to a write that succeeded, D-099 (e)).

- `entries`: 1 to `body.max_entries_per_call` (200) objects with `date` and `weight_kg`, plus the columns above the
  scale gave (`time`, `fat_pct`, `fat_mass_kg`, `muscle_mass_kg`, `bone_mass_kg`, `water_pct`, `bmi`, `visceral_fat`,
  `bmr_kcal`, `heart_rate_bpm`, `note`), or `water_kg` instead of `water_pct` (body water in kg as the website shows
  it; see "Imports"). Lean or fat-free mass is not sent: it is derived from the fat mass. `source`, for the whole
  call: `manual` (the athlete said the numbers) or `withings` (the assistant read them in the scale's account with its own browser tool). A `source` key inside an
  entry is refused.
- **All or nothing.** If any entry is not valid (a value out of range, a future date, an unknown key, a `source`
  inside an entry) nothing is written and the answer is `{"error": ..., "invalid": [{"index", "field", "reason"}]}`
  with every bad entry, so the batch is corrected once and sent again. An `error` without `invalid` (an unreadable
  log, a busy lock, a refused call) is said as it is: the coach does not resend blindly.
- **Answer:** `added` / `updated` / `unchanged` counts; `rows`, at most 20, the updated ones first, each with its
  `status` and, when updated, `changes` as `column: [old, new]` (the coach reads a replaced value back to the
  athlete); `rows_more` and a `note` when more rows were sent; `last_weigh_in`, the newest weigh-in now in the log;
  `file`.
- **Safe to repeat.** The merge is the one above, under the same lock and with the same backups as the CLI.
  Rebuilding the history is the same call repeated in batches.

**Notes** (D-101). `note` (120 characters) says what was different at that weigh-in: a late or salty dinner,
alcohol, clothes on, before the toilet, another time of day, travel. It is free text, in the athlete's words; the
usual conditions of the weigh-in are a coach note, written once. A weigh-in already in the log gets its note with a
`log_weigh_ins` call carrying its `date`, its `time` and its `weight_kg` exactly as `get_weight` (or `unexplained`)
gives them, plus the `note` and `source="manual"` (also `garmin-coach body add DATE KG --time HH:MM --note "..."`):
the row comes back `updated` with `changes.note`, and a merge that changes only the note keeps the row's `source`.
An empty note keeps the stored one: to remove a note, edit the file. When this morning's weigh-in is unusually far
from those of the last mornings and has no note, the brief says so (`unexplained`, docs/METRICS.md; body log only)
and the coach asks, once in the conversation. Garmin's weigh-ins cannot carry a note: the first row written to the log
would make it the source of every trend. A note never excludes a weigh-in from the trends.

**If the answer is not what was expected.** A note that comes back with other values changed, or as an `added` row,
means the weigh-in sent did not match the stored one. The coach does not try to undo it by sending old values back
(that could overwrite a real weigh-in): it tells the athlete what was written and that `garmin-coach body restore`
puts the log back (the coach never runs it, D-099).

What the coach does with it (`/coach weigh`, "registra la pesata", "ricarica tutte le pesate", after `/coach sync`)
is in the skill (`.claude/skills/coach/SKILL.md`, section "Body data") and, for Claude Desktop, in the
`instructions` pack; `tests/test_context.py` keeps the two in step and guards the safety rules too (the note rule
with `source="manual"`, "exactly what was written", "puts the log back", an error without `invalid`). In short:
- The body block of the brief is one more input: weight trend and composition in the daily check-in when a flag is
  raised, always in `week` and `race`. Single impedance readings are not interpreted; the 28-day comparison is.
- When the athlete states a weigh-in, or when the coach reads one from the scale's account, it calls `log_weigh_ins`
  with the values exactly as shown: never estimated, never filling a missing measure; then it says what was recorded.
- `/coach weigh` / "registra la pesata": with a browser tool and the athlete's Withings session open, read the latest
  measurements and record the ones newer than `body_log.last` (`get_sync_status`); otherwise ask for the numbers.
  `/coach sync` does the same step after the Garmin refresh.
- Rebuilding the history ("ricarica tutte le pesate"): the whole history oldest first, in batches of at most 200.
- If an entry is out of range, re-read the page: do not adjust the number to make it pass.
- Body values never go into the coaching state or the coach notes.
- No "three or four lines" or "in one line" limits: complete, well-articulated messages (D-102).

## Where weight is shown

One source at a time (D-097): the body log when it has a valid row (whatever the requested range), else Garmin's
weigh-ins in the cache, else the weight written in `athlete.yaml` (one row, dated `weight_date`, else the end of the
range). A log without a valid row (missing, empty, unreadable, every row broken) is not a source: the next one is used
and the log's problems are reported beside it. The source is always named, as «registro delle pesate», Garmin or
`athlete.yaml`. `body.weigh_ins(conn, inputs, start, end)` is the single accessor; it reads the local cache only.

| Where | What |
|---|---|
| Daily brief, section «Peso e composizione» (after «Recupero») | last weigh-in (the newest one recorded, whatever its time of day) with its measures and its note, a line for this morning's weigh-in when it is unusually far from the last mornings and has no note (`unexplained`), trend, 7/28-day means, 28-day slope, W/kg, the 28-day composition comparison from morning weigh-ins and the change of weight split into fat and lean; absent when there is no weight at all. Capped at 180 tokens |
| Brief flags | old last weigh-in (log only), fast loss, gain, fluid swing (with the weigh-in's note), lean share of a loss, excluded readings, the log's problems and `settings.yaml`'s invalid `body` values |
| 28-day pack | weekly means of the last 4 weeks (weight, fat %, muscle mass; table header `Settimana, Giorni, Peso medio, Grasso %, Muscoli kg` with a footnote on what a day's weight is), trend and slope, composition comparison |
| Athlete pack | the trend weight, its date and source, in the profile line. `athlete.yaml`'s weight is shown as "70.0 kg" and left out of a brief dated before `weight_date` |
| Dashboard, card «Peso e composizione» in «Salute e recupero» | the weight of each day (one representative weigh-in a day) with the trend line, the 28-day means of fat % and muscle mass, a table of today / 28 days / 90 days / a year ago (weight, composition, W/kg at today's FTP), and findings: fast loss, lean share of a loss, an old weigh-in near the target event, more W/kg, less fat with the lean mass stable; and a «Lo sapevi?» pattern, the weight the morning after a hard day (docs/DASHBOARD.md). The page shows a new weigh-in when it is next rebuilt (`dashboard`, `open_dashboard`, or a sync that stores new data when `dashboard.auto_update` is on and the page exists) |
| `get_daily_brief` | the same `body` block as JSON |
| `get_weight(start, end)` | the rows with every measure, `source`, and a `summary` as of `end`. With the log as source it makes no Garmin call and answers a plain dict (no `freshness`, no `error` key). It lists as many of the newest weigh-ins as fit the reply size, with `note: "N weigh-ins in this range: the newest M are listed"`; the log's own problems come in `problems` |
| `get_sync_status`, `status --json`, `doctor` | rows, first and last date, days since the last weigh-in, problems |
| `garmin-coach://knowledge/body-log` | the file verbatim (a UTF-8 BOM is dropped; read under the lock; a non-UTF-8 file does not raise) |

**One rounding rule.** Every body number shown is rounded half away from zero on its shortest decimal form
(`context/fmt.half_up` / `fmt.dec`, the Jinja filter `dec`, `insights.n_it`; the page's `nf` does the same): 70.05
shows as 70.1 in the packs, the profile line, the flags, the dashboard sentences and the page. A zero carries no sign.
Shown as stored: the measures of the «Ultima pesata» line and the weight of the «senza nota» line.

**Settings** (`settings.yaml`, block `body`): `morning_window` (`["03:00", "12:00"]`: two `HH:MM` strings, the first
before the second; both ends are included, to the second), `outlier_pct` (3.0, greater than 0), `backups` (20, at least
1), `max_entries_per_call` (200, at least 1). An invalid value falls back to its default and is reported in the
brief's «File personali» flag and in the dashboard's warning bar; the briefs and the page are still built.
`get_weight` does not surface these (see Known limits).

## Out of scope

- Any Withings API client, any upload to Garmin by program, any scheduler.
- Segmental composition and the advanced Withings metrics (the Body Fit does not produce them).

## Risks the owner accepts

- **Numbers read off a web page by a model can be wrong** (a misread digit, a changed page layout). Bounded by the
  ranges of Format, the outlier guard (docs/METRICS.md, D-098), the visible old → new report of every overwrite
  (Merge) and the fact that the file can be corrected by hand. Not eliminated.
- **Withings' terms of use may restrict automated access to its website.** The program does not access it; the
  owner's assistant does, in the owner's session, at the owner's request. It is the owner's decision. The fallback
  that needs no automation is Withings' own data export
  (<https://support.withings.com/hc/en-us/articles/201491377>), imported with `body import`, or dictating the
  weigh-in in the chat.
- **Health data in a cloud-drive folder.** Same exception as the coaching state (D-085): a personal account, never a
  work one. The local backups stay in the app data directory.

## Open questions

1. ~~Does the Garmin weight path work?~~ **Yes** (2026-12-08, D-014/D-030 amended): `weight.all` answers, values are
   grams, five weigh-ins with weight and BMI only (every composition field is null).
2. ~~Does Withings offer the export?~~ **Yes, free**: see Imports for the file and its header.
3. Which measures does the Withings website show for a Body Fit weigh-in, and with which units and precision? Is the
   time shown to the minute? *Partly answered by the export: weight, fat mass, bone, muscle and hydration in kg with
   two decimals, time to the second. The website may show more (fat %, BMI): to check on the Mac.*
4. Does Garmin Connect's import page accept a FIT weight file, show the composition, and accept several
   `weight_scale` messages in one file? Needed before the FIT export is built (below).
5. Is `os.replace` onto a Google Drive folder atomic on both machines (already open in D-088)?

## Deferred: FIT export

Not built (D-103); documented here as an option. `garmin-coach body export-fit [--since DATE] [--out DIR]` would
write FIT files of type `weight` with one `weight_scale` message per weigh-in, built with `garmin_fit_sdk.Encoder`
(already a dependency; `tests/fitgen.py` shows the encoder in use). Field map: `weight_kg → weight`,
`fat_pct → percent_fat`, `water_pct → percent_hydration`, `muscle_mass_kg → muscle_mass`, `bone_mass_kg → bone_mass`,
`visceral_fat → visceral_fat_rating`, `bmr_kcal → basal_met`, `bmi → bmi`; `timestamp` from date and time in the
machine's time zone (noon when the time is empty). There is no field for fat-free mass.

The athlete would upload the files by hand on Garmin Connect's import page. **garmin-coach generates files; it never
uploads them** (hard rule 2 unchanged). Before building the command, verify by hand with one file that the import
page accepts a weight file and shows the composition, and whether one file may hold several weigh-ins (open question
4). The five weight-only weigh-ins already in Garmin would be duplicated by an export of the same days: the command
would print that warning and `--since` would default to the day after the last Garmin weigh-in in the cache.

## Known limits

Deliberately not fixed; found by the reviews of Phase 7.

- **The lock is per machine.** Two computers writing within the sync delay of the shared folder can lose a weigh-in in
  the live file (it survives in the writing machine's local backups, or in a conflict copy).
- **A row removed on purpose comes back** if an older copy of the log is imported (a fill-only import adds weigh-ins
  the log no longer has; the output warns).
- **A hand-typed row with fewer cells than columns and an unquoted decimal comma** (`2026-12-03,,72,4`) is read as
  weight 72 and fat 4 %, with no problem reported: only rows with more cells than columns are caught. Quote the
  value, use a dot, or use `;` as the separator.
- **A file that is UTF-8 except for a stray invalid byte** is read as Windows-1252: accented letters become mojibake
  and the next write saves them so (the problem line is shown; the backup made by that write holds the original
  bytes).
- **A whole-number reading ("72") overwrites a more precise stored value** and takes the source (by design: a whole
  number is a correction, see Merge).
- **Within one batch, a row matched by rule 1 can still absorb another row of the same batch through rule 2**: only
  migration and rule-2 matches are protected.
- **An in-process reader can wait for the file lock** as long as a writer does (up to the lock timeout).
- **Dates like `12/8/2026` are read day first.**
- **`unexplained` is a prompt, not a detector** (docs/METRICS.md has the simulated rates); its threshold was never tuned
  on the owner's real data.
- **`get_weight` does not surface `settings.body.problems`** (an invalid `body` value of `settings.yaml`): the brief
  and the dashboard do.
- **Other settings blocks than `body` still raise on bad values.**
- **`test_golden_daily_brief` fails far west of UTC** (a coaching-state line says «ieri»): a test limit, CI runs in
  UTC.
- **Not verified by anyone:** the dashboard in a real browser beyond static screenshots (hover tooltips, dark theme at
  phone width); how an LLM really follows the new rules; Google Drive's behaviour with the atomic replace;
  `get_weight` with a year of weigh-ins end to end; `body import --from-garmin` end to end.
