# Phase 7 closing: handoff (temporary file, delete when the phase is closed)

Written 2026-12-09 at the end of a long session, so that a new session can finish closing Phase 7 (body log) without
the old conversation. Branch `feat/body-log`. Phase 7.5 (FIT export) is **not** being built: it stays a documented,
deferred option.

## Where things stand

1. Phases 7.0–7.4b are committed (last feature commit `75d7113`).
2. A final independent review of the whole phase (three reviewers: the log; metrics, packs and dashboard; documents
   and coaching rules) found real defects, mostly in the log code of 7.1. Three agents fixed them; their work is the
   commit that adds this file ("fixes from the final review"). On that tree `ruff`, `mypy` and the full `pytest`
   suite pass.
3. **Those fixes have NOT been independently re-checked.** The author's tests pass, which proved little every other
   time in this phase. Step 1 below is that re-check.
4. The reference documents (`docs/BODY.md`, `docs/METRICS.md`, `docs/DASHBOARD.md`, `docs/PLAN.md`, parts of
   `docs/DECISIONS.md` and `README.md`) do **not** yet describe the behaviour changed by the fixes: section "As built"
   below is the source for updating them.

## What is left, in order

1. **Independent re-check of the fixes** (one reviewer, another model than the author, fresh context, read-only,
   medium effort; give it the diff of the fix commit and the list in "What the final review found", not conclusions).
   Focus on the log (`body.py`): the `HH:MM:SS` migration rule, closest-candidate merge, the precision rule, fill-only
   import, restore, backup naming and pruning, the cp1252 fallback, the multi-process lock test. Ask it to try to
   lose or alter a weight with a sequence of legitimate operations, and to check the new tests by mutation. Also: the
   mirror-test tokens of the coaching rules were verified by simulation in memory, not by editing the files; one
   agent ran another agent's mutation script by mistake (it reports the files were restored): confirm
   `coach-instructions.md.j2` and `SKILL.md` are intact and say the same thing.
2. Fix what it finds; full suite; commit.
3. **Close the phase** (documents only):
   - fold `docs/PLAN-BODY.md` into `docs/BODY.md` and delete it (checklist below);
   - update the documents from "As built" below;
   - `docs/DECISIONS.md`: new D-103 (FIT export deferred) and the amendments listed below;
   - `docs/PLAN.md` and `README.md` (checklist below);
   - a "Known limits" section in `docs/BODY.md` (list below);
   - delete this file.
4. Ask the owner before opening the pull request to `main`.
5. Later, separately, with a cheap model: the code clean-up (list below).

The owner is short on credits: use Opus or Sonnet agents at medium effort, not copies of an expensive main session;
one re-check, not several.

## As built by the fixes (source for the documents)

### The log (`body.py`, `cli.py`, `mcp/tools.py`)

**Time.** `BodyRow.time` is `None`, `"HH:MM"` or `"HH:MM:SS"`, stored as given: seconds only when the source gives
them, `:00` kept (the export's `07:31:00` stays `07:31:00`; the Garmin import writes `HH:MM:SS`). Withings'
`00:00:00` still means "no time". Both forms sort as text. Error text: "must be a time as HH:MM or HH:MM:SS".

**Merge** (the log is indexed by date once per `add_rows`):
- Rule 1: same `(date, time)`.
- Migration rule (1b): the incoming row has seconds; a stored row of the **same source** holds `HH:MM` of that same
  minute and the same weight (precision rule included) → the stored row takes the incoming time, reported `updated`
  with `changes.time` only, once; the next replay is all `unchanged`.
- Rule 2: same day, weights within 0.05 kg, and either a time is missing, or the two sources differ and the times
  are at most 2 minutes apart (minutes, seconds ignored). Among candidates: exact weight first, then smallest time
  difference in seconds (a row without a time ranks after every timed one), then smallest weight difference.
- Merged time: an empty time is filled; within the same minute the time that has seconds wins; otherwise the
  earlier time.
- Precision: an incoming measure given with fewer decimals than the log writes (but at least one) is not a change
  when it equals the stored value rounded to those decimals (72.4 against a stored 72.43): the more precise value
  stays, whatever the order. A whole number ("72") is still a correction. `BodyRow.decimals` remembers how many
  decimals each measure was given with.
- Source: follows the incoming row only when a measure or an unknown column changes; a change of the note or of the
  time alone keeps the stored source.

**Reading.** More cells than columns are accepted only when the last header column is `note`, the source cell holds
a valid source and the rest validates (the extra cells are an unquoted comma inside the note). Otherwise the row is
reported (`riga N non valida (cells: 15 cells for 14 columns: quote a value that holds a comma, or use ; as the
separator)`) and kept exactly as typed. A stored row dated tomorrow is a normal row (the future-date check is an
input rule only: `body add`, `log_weigh_ins`, the Withings export refuse dates after today); only rows dated after
tomorrow are reported.

**Encoding.** The log is read as UTF-8 (BOM accepted), else as Windows-1252 with the problem line `body-log.csv non
è in UTF-8 (letto come Windows-1252, il «CSV» di Excel): sarà salvato in UTF-8 alla prossima scrittura`; the next
write saves it as UTF-8 (the original bytes are the undo copy). Neither encoding: `non leggibile: non è testo UTF-8;
salvarlo dal foglio di calcolo come «CSV UTF-8»`, never overwritten. Import files use the same fallback. The
knowledge resources never raise on a non-UTF-8 file.

**Import of a body-log-format file** (a conflict copy, a backup, the other machine's file): the default is
**fill-only** — new weigh-ins are added, empty values of existing rows are filled, a differing value is kept as
stored and listed (`kept weight_kg 72.4, the file says 74.2`, at most 20 weigh-ins), the source never changes.
`--overwrite` applies the file's values as before (refused, exit 2, on the Withings export and on `--from-garmin`).
`--dry-run` prints the same report. When weigh-ins are added from a copy the output warns that removed ones may have
come back.

**Withings export.** A comment over 120 characters is cut (119 + "…") with a warning; units are checked only on the
mass columns that are read.

**Restore.** `body restore` without a name puts back the newest copy whose content differs from the current log:
after any garmin-coach write that is the state before the write, and a second restore undoes the first. When every
copy equals the log it exits 1. `restore NAME` and `--list` as before. `body remove` and `body import` print
`undo with: garmin-coach body restore <copy>`.

**Backups.** New names `body-log.bak-YYYYMMDD-HHMMSSZ[-N].csv`, in UTC; old names without `Z` are still read (as
local time). Ordered by (UTC instant, number); a new copy is never stamped before the newest existing one. Kept: the
newest `body.backups` copies, plus the last copy of each of the previous 30 days that has one
(`DAILY_BACKUP_DAYS`), plus the copy that undoes the current write.

**Lock and replace.** Readers of the same process wait on a re-entrant thread lock; the replace is retried with
exponential backoff for about 2 s. A multi-process test covers the file lock.

**`get_weight`.** Lists as many of the newest weigh-ins as fit the reply size, with `note: "N weigh-ins in this
range: the newest M are listed"`. With the body log as source the answer is a plain dict (no `freshness`, no key
`error`).

**CLI.** `body add --time` accepts both time forms. `body show` has a `note` column when a listed row has one;
`--json` exits 1 with an unreachable folder. `body remove DATE [TIME] [--all]` (`--all` for rows with the same key,
or for the whole day). Import messages are English (`line N not valid (field: reason)`); the Italian `riga N non
valida` stays in the log's problem lines. A 4 000-row import and its replay take about half a second.

### Metrics, packs, dashboard

**One rounding rule.** Every body number shown is rounded half away from zero on its shortest decimal form
(`context/fmt.half_up` / `fmt.dec`, Jinja filter `dec`, `insights.n_it`; the page's `nf` already did): 70.05 shows
as 70.1 in the packs, the profile line, the flags, the dashboard sentences and the page. A zero carries no sign.
Shown as stored: the measures of the "Ultima pesata" line and the weight of the "senza nota" line.

**`change`** (in `summarize`, when the composition has fat mass and fat-free mass): `fat_kg` and `lean_kg` are the
differences of the 28-day means from the morning weigh-ins of the two composition windows; `weight_kg` is their sum
(the same weigh-ins); present when |`weight_kg`| ≥ 1.0 kg. `fat_share` / `lean_share` only when both differences
have the sign of the total. The lean warning fires when the weight is down and `lean_share` ≥ 0.40, or the weight is
down with the fat mass up. Sentences: same-sign loss «Calo di peso di 1.5 kg in 28 giorni (pesate del mattino), 45%
massa magra secondo la bilancia (da confermare…)»; fat up «…: massa magra -1.6 kg, massa grassa +0.4 kg secondo la
bilancia, quindi tutto di massa magra…». The 28-day pack words the same two cases. On the dashboard the fat-loss
strength is never shown with the lean item.

**Settings.** `BodySettings` validates: `morning_window` two `HH:MM` strings, the first before the second;
`outlier_pct` > 0; `backups` and `max_entries_per_call` ≥ 1. An invalid value falls back to its default and is
reported in the brief's «File personali» flag and in the dashboard's warning bar. (`get_weight` does not surface
these problems.)

**Other.** Source label «registro delle pesate». 28-day table header `| Settimana | Giorni | Peso medio | Grasso %
| Muscoli kg |` with a footnote saying what a day's weight is. Card: «1 pesata». `athlete.yaml` weight shown as
"70.0 kg" everywhere and left out of a brief dated before `weight_date`. The morning window includes both ends, to
the second. The fake Garmin weigh-in of the tests is at 12:00 GMT.

### Coaching rules (skill, both instruction branches, prompts, tool descriptions)

- If a note comes back with other values changed, or as an `added` row: the coach does not try to undo it; it tells
  the athlete what was written and that `garmin-coach body restore` puts the log back (never run by the coach).
- To add a note to a weigh-in already in the log: `date`, `time`, `weight_kg` exactly as `get_weight` (or
  `unexplained`) gives them, with the `note` and `source="manual"`.
- With `source` Garmin and an empty log: before the first weigh-in, the athlete runs
  `garmin-coach body import --from-garmin`.
- An `error` without `invalid`: say what it says, do not resend blindly.
- The "three or four lines" (dashboard) and "in one line" (weigh-in confirmation) limits are gone (D-102).
- Instructions limit 2 800 tokens (Italian 2 690, English 2 557). The mirror test guards the safety rules too.
- Tool descriptions mention the `body` block, `body_log`, the weight card; `explain_metric` finds the weight section
  by "peso", "weight", "composizione".

## Document mismatches still open (known)

- `docs/DECISIONS.md` D-101 (g) still describes the old remedy ("send the old values back; `added` → the athlete
  removes the row"): replaced by `body restore`. Its last sentence (the Windows `PermissionError` retry) belongs to
  D-095.
- `README.md` near line 212 still says «ne restano 20 in `<dati>/backups/`»: the pruning rule changed.
- `docs/BODY.md`: time forms, merge rules, fill-only import, restore, backups, encoding, settings validation, the
  first weigh-in with a Garmin source, "no MCP tool deletes", "the source alone is not a change".
- `docs/METRICS.md`: "Fat / lean share", the flag row "Lean share of a loss", "Weekly means", the rounding rule.
- `docs/DASHBOARD.md`: the lean item's wording; the fat-loss strength never with the lean item.
- `tests/test_mcp_tools.py::test_metric_section_lookup`: add asserts for the new aliases ("peso", "composizione").
- `mcp/tools.py::get_weight` does not surface `settings.body.problems`.

## Closing checklist (from the documents reviewer)

**Fold into `docs/BODY.md` before deleting `docs/PLAN-BODY.md`** (give BODY.md stable sections "Format", "Merge",
"Writing", "Imports", "Deferred: FIT export", "Known limits"): §2.1 the format table (units, ranges, decimals,
derived values, note rules); §2.2 tolerant reading; §2.3 merge rules as they are now; §2.4 writing (lock, backups,
`ProfileUnavailable`, no MCP tool deletes); §3 imports (the verified Withings export: header in Italian or English,
position fallback, lb/st refused, hydration kg → `water_pct`, `00:00:00` → no time, comment → note; `--from-garmin`:
missing days only, GMT → local); §1.3 out of scope; §1.4 the risks the owner accepts; §10 open questions Q3 (what the
Withings website shows), Q4 (Garmin Connect's FIT import page), Q5 (atomic replace on the Drive volume); §9 the FIT
export design as a deferred option ("generates, never uploads"; needs Q4 first). History that can go: §1.1–§1.2
(D-094…D-097), §4 (goes to PLAN §4), §5–§8 plans, §11 phase logs, §12.

**References to `PLAN-BODY.md` that would dangle** (replace with `docs/BODY.md`): `.gitignore`,
`config/settings.example.yaml`, `docs/BODY.md`, `docs/DECISIONS.md` (the Phase 7 header and several entries, plus
bare "§2.3 rule 1"), `docs/METRICS.md` (heading), `docs/PLAN.md`; in `src/garmin_coach/`: `athlete.py`, `body.py`
(header and bare §-references), `cli.py`, `context/builder.py`, `dashboard/insights.py`, `doctor.py`,
`mcp/tools.py`, `metrics/body.py`, `settings.py`; in `tests/`: `test_body.py`, `test_body_import.py`,
`test_body_metrics.py`, `test_context.py`, `test_dashboard.py`, `test_mcp_tools.py`. Use `grep -rn "PLAN-BODY\|§"`.

**`docs/PLAN.md`:** §4 layout (add `body.py`, `metrics/body.py`, `docs/BODY.md`, the example CSV, the body tests,
`tests/dom_stub.js`); §5.1 locations (`body-log.csv` in the user config row; backups and lock are local); §8 packs
(weight section ≤ 180 tokens, weekly table, trend weight in the athlete pack, instructions ~2 700 tokens); §9 (the
sentence "every tool and resource calls `ensure_fresh()` first" is not true for `get_weight` with the log and for
the write tools; add the resource `garmin-coach://knowledge/body-log`); §11 (the `body:` settings block; a
paragraph on `body-log.csv`); §12 Phase 7 "Done 2026-12-09 (7.0–7.4b), reference BODY.md, D-094…D-103; owner's
live acceptance open; 7.5 deferred".

**`README.md`:** the status row of phase 7 («fatta, prove dal vivo sul Mac in corso; export FIT verso Garmin Connect
rimandato (D-103)»); the backups sentence near line 212; `body restore` (it now undoes the last write); the import
of a copy (fill-only, `--overwrite`).

**`docs/DECISIONS.md`:** D-103 FIT export deferred; D-095 amended (source alone is not a change; `HH:MM:SS` and the
migration rule; closest candidate; precision; fill-only import; restore; UTC backup names and pruning; cp1252; the
retry); D-099 (no MCP delete tool; the coach never runs `body remove` or `body restore`); D-100/D-101 amended for
the new `change` definition and the rounding rule; D-101 (g) corrected; the Phase 7 section header ("2026-12-08..09,
docs/BODY.md").

**Known limits to write in `docs/BODY.md`:**
- The lock is per machine: two computers writing within the sync delay of the shared folder can lose a weigh-in in
  the live file (it survives in the writing machine's local backups, or in a conflict copy).
- A row removed on purpose comes back if an older copy of the log is imported.
- `unexplained` is a prompt, not a detector (docs/METRICS.md has the simulated rates); its threshold was never tuned
  on the owner's real data.
- `test_golden_daily_brief` fails far west of UTC (a coaching-state line says «ieri»): a test limit, CI runs in UTC.
- Dates like `12/8/2026` are read day-first.
- Other settings blocks than `body` still raise on bad values.
- Not verified by anyone: the dashboard in a real browser beyond static screenshots (hover tooltips, dark theme at
  phone width); how an LLM really follows the new rules; Google Drive's behaviour with the atomic replace.

**Owner's live acceptance, still open (on the Mac unless said):**
1. «registra la pesata di stamattina» records today's weigh-in read from the Withings website.
2. The same request again reports `unchanged`.
3. «ricarica tutte le pesate» rebuilds a deleted log.
4. On Windows, after the folder synced, `/coach` quotes the new weigh-in.
5. The dashboard shows the weight card with the real log; without body data, no card and no error.
6. A weigh-in recorded with «ieri sera pizza» shows the note in the next brief and on the chart.
7. This morning's weigh-in about 1 kg (≥ 1.2 %) above the last mornings, without a note: the coach asks once, and the
   answer lands on that row (`updated`, only `changes.note`, source unchanged).
8. The tone of the coach's answers (D-102).

## Code clean-up, for later (no behaviour change)

Duplicated `_minutes` / time helpers between `body.py` and `metrics/body.py`; `MORNING_WINDOW` and `OUTLIER_PCT`
duplicated between `metrics/body.py` and `BodySettings`; the page hard-codes "14 giorni" (`EXCLUDED_DAYS`);
`metrics.body.trend()` used only by tests; `_window`'s unused `offset`; lines over 120 characters in the skill.

## What the final review found (for the re-check's brief)

Log: two weigh-ins in the same minute lost one; rule 2 merged into the first candidate; a less precise reading
overwrote a more precise one; an unquoted decimal comma was misread silently; `body restore` was a no-op that said
"restored"; backup names in local time; `PermissionError` on Windows with readers in the same process; importing a
copy overwrote corrections; backups kept by count only; Excel's cp1252 CSV made the log unreadable; `get_weight`
returned an error for a year of weigh-ins; rows dated tomorrow duplicated on every write (latent); Withings
long comments and unmapped units; CLI output defects; a slow 4 000-row import.
Metrics and dashboard: brief and dashboard rounded the same value differently; "103% massa magra" in the 28-day
pack; the weight change and its fat/lean split came from different weigh-ins; "1 pesate"; mixed decimals; body
settings not validated; thresholds never tested at their edge; the golden test depended on the time zone.
Rules and documents: the unsafe "send the old values back" remedy; no rule for adding a note later; no warning that
the first log row replaces Garmin's history; length limits contradicting D-102; the mirror test not guarding the
safety rules; stale statements in README and in older decisions.
