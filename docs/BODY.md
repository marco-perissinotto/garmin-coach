# Body log

Weight and body composition live in `body-log.csv`, one row per weigh-in, in the profile folder: `<app data>/config/`,
or the folder set with `garmin-coach profile link`, shared between machines with the other personal files (D-094).
garmin-coach never contacts Withings. The design and the remaining phases are in `docs/PLAN-BODY.md`; it will be
folded into this document when Phase 7 is complete. Formulas are in `docs/METRICS.md`.

## The file

UTF-8, comma-separated, dot decimals, rows sorted by date and time. Only `date` and `weight_kg` are required:

`date,time,weight_kg,fat_pct,fat_mass_kg,muscle_mass_kg,bone_mass_kg,water_pct,bmi,visceral_fat,bmr_kcal,heart_rate_bpm,source,note`

`time` is the local wall clock (`HH:MM`), empty when unknown. `source` is `withings` (read from the Withings website
in the chat), `withings-export` (Withings' data export), `manual` (typed or dictated) or `garmin` (copied from the
cache). Ranges and the merge rules are in PLAN-BODY §2. The file can be edited by hand or in a spreadsheet: a row
that cannot be read is reported (`doctor`, `status`, the brief's flags) and kept as it is; a file whose header lacks
`date` or `weight_kg` is reported and never overwritten. Example: `config/body-log.example.csv`.

## Filling it

| How | Command |
|---|---|
| One weigh-in | `garmin-coach body add 2026-12-08 72.4 --time 07:12 --fat-pct 12.1` |
| Withings' export (`weight.csv` of the account data export, free) | `garmin-coach body import weight.csv` (`--dry-run` first to see what changes) |
| A copy of the log (a conflict copy, a backup, another machine's file) | `garmin-coach body import "body-log (1).csv"` |
| The weigh-ins already in the Garmin cache, for the days the log lacks | `garmin-coach body import --from-garmin` |
| From the chat | the coach calls `log_weigh_ins`: "registra la pesata", `/coach weigh` (below) |

Imports are all or nothing (`--skip-invalid` takes the valid rows) and safe to repeat: weigh-ins already there are
reported as `unchanged`. `garmin-coach body show [--days N] [--json]` lists the rows, `body remove DATE [TIME]`
deletes one. Every version written is copied to `<app data>/backups/` (20 kept, `body.backups`), so
`garmin-coach body restore` brings back the last state after a deletion or a bad edit; `restore --list` lists the
copies, `restore NAME` puts back a given one.

## Recording from the chat

`log_weigh_ins(entries, source="manual")` is the third MCP tool that writes, like the other two only to a local
profile file. It never contacts Garmin or Withings and its answer has no `freshness`.

- `entries`: 1 to `body.max_entries_per_call` (200) objects with `date` and `weight_kg`, plus the columns above the
  scale gave (`time`, `fat_pct`, `fat_mass_kg`, `muscle_mass_kg`, `bone_mass_kg`, `water_pct`, `bmi`, `visceral_fat`,
  `bmr_kcal`, `heart_rate_bpm`, `note`). `source`, for the whole call: `manual` (the athlete said the numbers) or
  `withings` (the assistant read them in the scale's account with its own browser tool).
- **All or nothing.** If any entry is not valid (a value out of range, a future date, an unknown key, a `source`
  inside an entry) nothing is written and the answer is `{"error": ..., "invalid": [{"index", "field", "reason"}]}`
  with every bad entry, so the batch is corrected once and sent again.
- **Answer:** `added` / `updated` / `unchanged` counts; `rows`, at most 20, the updated ones first, each with its
  `status` and, when updated, `changes` as `column: [old, new]` (the coach reads a replaced value back to the
  athlete); `rows_more` and a `note` when more rows were sent; `last_weigh_in`, the newest weigh-in now in the log;
  `file`.
- **Safe to repeat.** The merge is the one of the importers (PLAN-BODY §2.3), under the same lock and with the same
  backups as the CLI. Rebuilding the history is the same call repeated in batches.

**Notes** (D-101). `note` (120 characters) says what was different at that weigh-in: a late or salty dinner,
alcohol, clothes on, before the toilet, another time of day, travel. It is free text, in the athlete's words; the
usual conditions of the weigh-in are a coach note, written once. A weigh-in already in the log gets its note with a
`log_weigh_ins` call carrying its `date`, its `time` and its `weight_kg` exactly as stored, plus the `note` (also
`garmin-coach body add DATE KG --time HH:MM --note "..."`): the row comes back `updated` with `changes.note`, and a
merge that changes only the note keeps the row's `source`. An empty note keeps the stored one: to remove a note, edit
the file. When this morning's weigh-in is unusually far from those of the last mornings and has no note, the brief
says so (`unexplained`, docs/METRICS.md; body log only) and the coach asks, once in the conversation. Garmin's
weigh-ins cannot carry a note: the first row written to the log would make it the source of every trend. A note
never excludes a weigh-in from the trends.

What the coach does with it (`/coach weigh`, "registra la pesata", "ricarica tutte le pesate", after `/coach sync`)
is in the skill (`.claude/skills/coach/SKILL.md`, section "Body data") and, for Claude Desktop, in the
`instructions` pack; `tests/test_context.py` keeps the two in step.

## Where weight is shown

One source at a time (D-097): the body log when it has a valid row, else Garmin's weigh-ins, else the weight written
in `athlete.yaml`. The source is always named.

| Where | What |
|---|---|
| Daily brief, section «Peso e composizione» (after «Recupero») | last weigh-in (the newest one recorded, whatever its time of day) with its measures and its note, a line for this morning's weigh-in when it is unusually far from the last mornings and has no note (`unexplained`), trend, 7/28-day means, 28-day slope, W/kg, the 28-day composition comparison from morning weigh-ins; absent when there is no weight at all |
| Brief flags | old last weigh-in (log only), fast loss, gain, fluid swing (with the weigh-in's note), lean share of a loss, excluded readings |
| 28-day pack | weekly means of the last 4 weeks (weight, fat %, muscle mass), trend and slope, composition comparison |
| Athlete pack | the trend weight, its date and source, in the profile line |
| Dashboard, card «Peso e composizione» in «Salute e recupero» | the weight of each day (one representative weigh-in a day) with the trend line, the 28-day means of fat % and muscle mass, a table of today / 28 days / 90 days / a year ago (weight, composition, W/kg at today's FTP), and findings: fast loss, lean share of a loss, an old weigh-in near the target event, more W/kg, less fat with the lean mass stable; and a «Lo sapevi?» pattern, the weight the morning after a hard day (docs/DASHBOARD.md). The page shows a new weigh-in when it is next rebuilt (`dashboard`, `open_dashboard`, or a sync that stores new data when `dashboard.auto_update` is on and the page exists) |
| `get_daily_brief` | the same `body` block as JSON |
| `get_weight(start, end)` | the rows with every measure, `source`, and a `summary` as of `end`. With the log as source it makes no Garmin call |
| `get_sync_status`, `status --json`, `doctor` | rows, first and last date, days since the last weigh-in, problems |
| `garmin-coach://knowledge/body-log` | the file verbatim |

Settings (`settings.yaml`, block `body`): `morning_window` (`["03:00", "12:00"]`), `outlier_pct` (3.0), `backups`
(20), `max_entries_per_call` (200).
