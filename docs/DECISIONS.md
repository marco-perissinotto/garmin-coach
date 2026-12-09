# Decisions log

ADR-style notes appended during implementation. Each entry: context → decision → consequence. Dates are 2026-10-28
unless stated.

## Phase 0

**D-001 Repo location.** On Windows, OneDrive Known Folder Move can redirect "Documents" to
`%USERPROFILE%\OneDrive - <organisation>\Documents`, while `%USERPROFILE%\Documents` may still exist as a plain local
folder. The repo must live in a folder that is not synced; `doctor` checks this with `is_cloud_synced()` (OneDrive
env vars and path markers).

**D-002 Owner data moved out of the repo.** `athlete.yaml`, `events.yaml`, `history.md` and `coach-notes.md` moved from
`docs/` to `%LOCALAPPDATA%\garmin-coach\config\`. `.gitignore` ignores these names anywhere; only `config/*.example.*`
are versioned. `docs/knowledge-transfer-prompt.md` contains no personal data and stays in the repo.

**D-003 Secret scanning.** `.githooks/pre-commit` (enabled with `git config core.hooksPath .githooks`) refuses staged
diffs containing a key-shaped string (`GCDC_` + ≥ 8 chars) or a JWT; `tests/test_redaction.py` scans every committable
file the same way. The literal prefix never appears in code (it is built as `"GCDC" + "_"`). A plain `git grep GCDC_`
still matches the *prose* of `docs/PLAN.md` (the rule text itself); no key-shaped string exists in the repo.

**D-004 MCP SDK 2.x.** The installed `mcp` is 2.3: `FastMCP` was renamed `MCPServer` (`mcp.server.mcpserver`).
The plan's "FastMCP" means this class.

## Phase 1: schema (deviations from PLAN §5.2)

**D-010 HRV baseline (answers §14 Q1).** `HrvSummaryDTO.baseline` is `BaselineScoreDTO {lowUpper, balancedLow,
balancedUpper, markerValue}`. Columns: `baseline_low_upper`, `baseline_balanced_low`, `baseline_balanced_upper`,
`baseline_marker` (instead of the placeholders `baseline_low/upper`).

**D-011 `raw_payload.last_seen_at`.** An identical body is not re-inserted (dedupe by hash) but its `last_seen_at` is
bumped. Normalization replays payloads in `last_seen_at, id` order, newest non-null wins (`COALESCE` upserts; activity
list rows replace the summary columns). Incremental normalization and `normalize --all` therefore yield identical
tables (tested).

**D-012 `profile_snapshot` primary key `(taken_at, kind)`.** `taken_at` is the raw row's first `fetched_at`, so
re-seeing an identical body adds no snapshot.

**D-013 Extra columns/tables.** `activity.summary_hash` (detects edited activities), `sync_state.note`,
`job.force`, `job.cancel_requested` (cross-process cancel), and the `endpoint_cap` table (learned window caps;
`cap_days = 0` = endpoint rejected, see D-030).

**D-014 Weight units.** The spec documents kilograms; Connect historically returns grams. Values < 1000 are
treated as kg and stored as grams (`weight_g`, `muscle_mass_g`). To verify against real weigh-ins (none yet, see D-030).
Verified 2026-12-08 on five weigh-ins entered in Garmin Connect: `weight.all` returns grams (`70000.0` for 70.0 kg)
and the BMI; body fat, water, bone and muscle mass are null for weigh-ins typed on the website.

## Phase 1: sync behaviour

**D-020 Activity search uses `client.get()`.** The official wrapper `search_activities()` lacks `sortBy`/`sortOrder`;
the documented params are passed through `get()` (PLAN §0.4 allows `get()`).

**D-021 Dynamic activity discovery.** The plan is computed before execution, except for activity paging and details:
after each search page the planner adds the next page and detail/workouts calls, and `calls_planned` grows.

**D-022 Paging stop rule.** The list is newest first, so recent refreshes page further only when *every* row of a full
page is new or changed (max 3 pages). The literal rule ("stop when a page has only known IDs") would cost one extra page
per new activity. Backfill pages through the whole window.

**D-023 Aligned backfill chunks.** Backfill range chunks are aligned to fixed windows (anchor 2000-01-03), so a backfill
resumed on a later day finds the same `sync_state` keys and does not refetch history. Activity list pages are keyed by
start date, so a backfill resumed on another day re-pages the list (≈ 2–4 calls).

**D-024 Backfill completes A, C, E too.** A finished H job also marks A, C and E fresh: it fetched the same endpoints with
a window ending today. B (today's single-day endpoints) is not covered.

**D-025 404 tombstones (partial answer to §14 Q4).** 404 = no data, counted as success. For days before yesterday it is
not retried for 24 h; for today/yesterday it follows the tier TTL, because the watch may sync later.

**D-026 Tier-level TTL in the runner.** Without `--force`, a refresh job skips tiers that are still within their TTL
(`sync` twice in a row makes 0 calls), and within a stale tier the fresh slices are skipped too.

**D-027 Weight in backfill.** Backfill uses `weight.all` only (every weigh-in); `weight.range` is used in the 7-day C
refresh, which saves ~12 calls.

**D-028 "Today" = this machine's local date (§14 Q7, partial).** The profile time zone Garmin reports may be a
different zone name with the same offset as the machine's. Travel behaviour still to be confirmed.

**D-029 CLI process model.** `sync`/`backfill` run their job in-process and show a progress bar; Ctrl-C kills the job,
which the next start marks `orphaned` and resumes. `--background` spawns a detached `garmin-coach` child process,
because a thread would die with the CLI.

## Phase 1: findings from the first live backfill

**D-030 `weight.all` returns 400 for every window, down to 1 day.** On the first real backfill the 400-halving rule
cascaded into ~50 single-day calls, after which Garmin answered 429 three times and the circuit breaker opened
(2 h cooldown on tier H). Fix: halving stops at 7 days; a 400 on a window ≤ 7 days marks the endpoint *rejected* for 7
days (`endpoint_cap.cap_days = 0`), drops its remaining calls in the run, and counts as tombstoned, so the tier can still
complete. After 7 days it is probed again. The 400 body is now logged (redacted, ≤ 200 chars) to learn the cause.
Hypothesis: the account has no weigh-ins. Confirmed 2026-12-08: with weigh-ins in the account, `weight.all` answers
200 with a list (the endpoint was no longer marked rejected), and the 7-day C refresh stored them.

**D-031 Rate limit data point (§14 Q6).** The 429s arrived after ~195 calls in ~2 min, right after the 400 flood on a
single endpoint, so this may be per-endpoint abuse protection rather than a global budget. No `Retry-After` was
recorded (logging added: every 429 is now logged with attempt, run call count and `Retry-After`). Backfill jobs now
use `backfill_call_gap_ms: 1000` (on-demand refreshes keep 500 ms).

**D-032 Normalization per call, in the same transaction as the raw write.** In the live kill test, job #1's 78 payloads
were stored raw but never normalized, because normalization ran only at the end of a run. Now every successful call
commits `raw_payload` + normalized rows + `sync_state` atomically. Activity paging decisions are taken *before* the
page is normalized. Covered by `test_killed_run_leaves_normalized_tables_consistent`.

**D-033 Budget-limited backfills chain automatically.** A coach that knows the whole Garmin history of a
long-standing account needs about a thousand calls or more. A backfill job that ends `partial` only because of
`backfill_budget_calls` now enqueues its continuation (same trigger) *before* turning terminal, so the history loads
in one go; `backfill` in the CLI follows the chain. Orphaned/cancelled continuations are still picked up by the next
startup check. For a full history set e.g. `backfill_days: 4000` and `backfill_call_gap_ms: 1500` in
`settings.yaml` (~25 min in the background for ~1 000 calls). Covered by `test_budget_limited_backfill_chains_until_done`.

**D-034 Window caps are learned on success, never below 7 days.** Launching the full-history backfill planned 4 886
calls instead of ~1 050: the first live run had persisted a learned cap of 1 day for `weight.all` at the moment of
each 400, before knowing whether the smaller window worked, so 4 000 days became 4 000 one-day calls. The job was
cancelled after 11 calls. Now a shrunk window that *succeeds* sets the cap (≥ 7 days), and the planner ignores any
stored cap below 7 days. The stale row was deleted. Regression test:
`test_learned_cap_only_after_success_and_never_below_7_days`.

**D-035 Persistent 5xx on a range call halves the window.** During the full-history load, `usersummary.range`
answered HTTP 500 (after 5 tries) to the full-year windows 2023-12-28..2024-12-26 and 2024-12-27..2025-12-26, while
half-year windows worked. A `ServerError` on a range call wider than 7 days now splits it like a 400 does; the cap
learned on success (182 days) is used from then on. Unlike a 400, a 5xx never disables the endpoint.

**D-036 Full-history result (2026-10-28).** 4 chained backfill jobs, ~1 050 HTTP calls at 1.5 s, no 429. Each data
type starts when the devices of the time began recording it, and gaps in the activity list come from Garmin, not from
the sync. `weight.all` was rejected again (body `{}`) on an account without weigh-ins; the endpoint stays disabled
for 7 days at a time.

## Phase 2: metrics and context packs

**D-040 No VO2max: efficiency proxies instead.** `vO2MaxValue` is empty on every activity of the test account and no other
Personal API payload carries VO2max. `metrics_daily.vo2max_run/bike` stay NULL; the packs show running metres per
heartbeat and cycling watts per bpm on steady sessions, indoor and outdoor apart (`docs/METRICS.md`).

**D-041 Schema v2/v3.** v2 adds per-activity fields needed by the metrics (HR time in zone, mean-maximal power,
running cadence, grade-adjusted speed, multisport parent flag) and rebuilds the normalized layer from raw offline.
v3 adds `derived_state` (fingerprint of the data `metrics_daily` was computed from). A migration can declare that it
needs a rebuild; `db.connect` runs it.

**D-042 TRIMP fallback calibrated to Garmin load.** Calibration factor = median of `load / TRIMP` on activities
having both (close to 1 in practice); older rides recorded without Garmin load use the fallback.

**D-043 Readiness HRV penalty scales with consecutive nights below the normal range.** Garmin's HRV status follows
the weekly average and stayed BALANCED in a synthetic case of 3 nights clearly below the range; a flat −0.25 still
gave 75% of the HRV points. Now −0.25 after 1 night, −0.5 after 3+.

**D-044 Packs are written in Italian** (the owner's `advice_language`), including Garmin enum labels (sleep quality,
HRV status, training-effect label). `coach-instructions.md` has an English variant for other languages; the other
templates are Italian only for now.

**D-045 Metrics are cached, packs are rendered on demand.** A full recompute over ~3 800 days takes ~0.7 s, too close
to the 1 s budget of `context show --offline`. Metrics are recomputed after every sync that stored data
(post-run hook in Runner → `App.post_run`) and when the fingerprint changes; `show` renders from `metrics_daily`
(~0.05 s). The hook never raises: a rendering failure cannot fail a sync.

**D-046 Lazy imports for fast offline commands.** `requests`, the official client, the sync engine and `rich` are
imported only when needed (`garmin/errors.py` split from `client.py`; `secrets.py` duplicates two constants of the
official package, guarded by a test). `context show daily --offline`: median 0.86 s wall clock over 15 runs on the
Windows laptop (rendering ~0.05 s; the rest is Python start-up; occasional antivirus spikes up to ~4 s).

**D-047 Flags beyond the plan.** The brief also flags: yesterday's load ≥ 2× the chronic daily load (the readiness
score barely moves after a single hard day), no sleep data for last night (watch not synced), events within 7 days,
and problems loading the owner's files.

**D-048 Daily HR maximum is not used.** Garmin's daily HR maximum can be an
optical artefact (values typical of hard efforts seen on rest days), so `daily.hr_max` is not used by any metric or pack.

## Phase 3: MCP server and Claude integration (2026-10-29)

**D-050 One SQLite connection per tool call.** The SDK runs sync tools in worker threads, so two questions can run
at once. Each call opens its own connection and its own freshness gate; the refresh lock (with its double-check)
keeps refreshes single, and the "one background job" guard of the gate is now process-wide instead of per gate
instance. Covered by `test_concurrent_calls_make_one_refresh`.

**D-051 Tool contract.** Tool logic lives in `mcp/tools.py` (`CoachService`), registration and model-facing
descriptions in `mcp/server.py`. Tools never raise: bad input and internal errors come back as `{"error": ...}`;
a missing API key adds an `error` pointing to `doctor` while the cached data is still served. Payload guard:
60 000 characters per answer, plus per-tool caps (92 days day-by-day, 731 days by week, 100 activities, 40 splits,
Body Battery curve at 15 min, HR samples averaged per 10 min). `get_daily_brief` returns the brief as structured JSON
(the Italian labels of the packs included); the Markdown is available through `get_context_pack`. A brief for a past
date is built "as of" that day, while metrics are always computed for the real today.

**D-052 `max_age_minutes=0`.** Two gate bugs found in the live test: after a forced refresh the answer still said
`stale=true` (with max age 0 every age is stale, including the tier just refreshed), and forced background tiers were
enqueued without `force`, so the job skipped them as fresh. Fixed: tiers refreshed by the request count as fresh, and
the background job inherits `force`. In the MCP layer, 0 forces only the synchronous tiers (A/B) when the tool needs
them ("I just synced my watch" = ~7 calls, not ~20); background tiers are forced only when they are all the tool needs.

**D-053 Lazy activity detail does not touch tier state.** `get_activity` on an activity without detail runs the two
calls with an empty tier set, so a single-activity fetch never marks tier A fresh; cooldowns on A are respected.

**D-054 `refresh` rate limit.** Once per tier per 5 minutes, counting only refresh jobs requested through MCP: a
startup or freshness-gate job must not block "I just synced my watch" right after Claude starts. An active job that
already covers the tiers is returned instead of enqueuing another (unless `force`).

**D-055 Prompts.** The five prompts embed the packs they need and give their instructions in the owner's
`advice_language` (Italian or English). `explain_metric` quotes the matching section of `docs/METRICS.md`, read from
the repo the server runs from (`uv run --project`).

**D-056 Client registration.** The Microsoft Store build of Claude Desktop keeps its config in
`%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\`, not in `%APPDATA%\Claude\`; `install` picks the package
folder when it exists. The `uv` path is absolute but not symlink-resolved (the WinGet/Homebrew shim survives uv
upgrades). The file is backed up (`.bak`), other entries are kept, invalid JSON is refused. `--dry-run` prints only the
garmin-coach entry, because other servers' entries may carry their own secrets. `install claude-code` replaces our
own entry (`claude mcp remove` then `add`). The committed `.mcp.json` uses `uv` from PATH and `--project .`, so it is
portable between machines.

**D-057 HTTP mode.** `mcp --http` serves streamable HTTP on 127.0.0.1 only, behind the SDK's bearer-token check with
a random token generated at each start and printed to stderr (never logged).

**D-058 Measurements.** Server start to MCP `initialize` over stdio: 1.6–2.1 s; about 0.9 s of it is importing the
MCP SDK, our modules add ~0.1 s. A tool on a fresh cache answers in ~0.05 s; a live forced A+B refresh made 7 calls
in 4–8 s (the activity search alone took 0.9–4.3 s on Garmin's side). The `daily_checkin` prompt is ~5k tokens with
a real multi-year account.

## Coaching state (2026-10-30)

**D-060 Short-term state is a separate, overwritable YAML file.** `coach-notes.md` is append-only and for durable
rules (PLAN §11.2); mixing in symptoms, plans and pending decisions would make the rules file grow with stale facts
and the skill would have to parse dates to ignore them. `coaching-state.yaml` in the config folder holds the
*current* state only, with three typed sections (reported symptoms, scheduled plan, decisions open/taken), a
file-level `updated` timestamp and the same limits/redaction as the note tool. YAML + pydantic because the other
owner inputs already work that way, because per-section overwrite and typed dates need structure, and because the
model never reads the raw file (it gets JSON from the tools and Markdown from the brief). Implemented in `state.py`
(pure, no MCP imports); the schema is in PLAN §11.3.

**D-061 Per-section replace.** `update_coaching_state` replaces the sections it receives and keeps the others; an
empty section clears it; `confirm=true` bumps the date without changes. Whole-file replace risks silently dropping
a section the model did not re-read; item-level patching needs ids the model would have to track. A section is at
most 8–14 short items, cheap to restate. The answer lists the sections written in `changed` (`["confirmed"]` for a
bare confirmation).

**D-062 The state enters the daily brief, not the profile.** `ContextPack.coaching_state` is the same object
`get_coaching_state` returns (with `state: null` and a note when there is no file, `state: null` and `problems` when
the file is unreadable), rendered right after "Segnali" (reported symptoms outrank HRV and sleep); it is `None` only
in past-date packs, which omit the section and the `get_daily_brief` key. `daily_token_budget` default
2 500 → 3 500 because a full state is ≈ 1 000 tokens (tested with a state near the 4 000-character cap).
Extended 2026-12-08 (Phase 7.2): 3 500 → 3 700 for the body block of the brief (capped at ~150 tokens; 180 since D-101 (e)), tested
with a full state **and** a body block with every measure.
`get_coaching_state` exists for explicit re-reads; `get_athlete_profile` is unchanged.

**D-063 Stale = older than `context.state_stale_days` (7).** Flagged in the brief and in the tool answer, confirmed
by the coach with the athlete; never auto-deleted or hidden. `plan_expired` and `decisions_due` are derived on read
(the plan end is `plan.to`, or the last plan day when a hand edit left `to` out). A due decision is flagged "entro
oggi" on its deadline and "scaduta il dd/mm" once the deadline has passed. Symptoms older than 28 days are a skill
rule ("propose moving it to history.md"), not a tool rule.

**D-064 Validation, limits, atomic write.** Same path as `append_coach_note`: whitespace collapse, `redact()`,
min 3 / max 300 characters per text, item caps per section, 4 000 characters per file; dates ISO within
today − 7 .. today + 90 (`since`/`noted`/`date` not in the future). Read-modify-write under a lock, temp file +
`os.replace`, LF line endings, no YAML anchors, the fixed header re-emitted (hand comments are dropped, the header
says so). A partial update refuses to overwrite a file it cannot parse; passing all three sections replaces it.
Amendment: the lower bound of the date window (today − 7) applies only to the sections being written. Reading a
file applies the limits and the rules that cannot expire (not in the future, at most today + 90), so a state kept
for weeks is flagged stale instead of turning "invalid", and an update of one section never fails because of the
dates of another. "Today" always comes from the injectable clock (`load_inputs(paths, today)`, `save_state(…, now)`).

**D-065 The metrics fingerprint excludes the state.** `inputs_mtime()` used the newest mtime of every file in
`config/`, so each state write would have forced a ~0.7 s `metrics_daily` recompute (D-045). It now looks only at
`athlete.yaml` and `events.yaml` (`builder.METRICS_INPUTS`); edits of the Markdown files no longer trigger it either
(extended by D-096: the body log is outside the fingerprint too).

**D-066 Migration is manual and one-off.** When the brief carries no state, the skill tells the coach to propose an
initial state from state-like lines found in `coach-notes.md`; the owner deletes those lines by hand. The note tool
stays append-only (no delete surface), there is no DB migration, and `doctor` does not try to classify note lines:
it only reports the state file as absent ("none yet"), unreadable, or present with its age and size.

## Phase 5a: FIT ingestion (2026-10-31)

The design document `PLAN-FIT.md` guided the implementation and was removed afterwards, as the coaching-state design
was: `FIT.md` holds the schema and the ingestion rules, these entries hold the decisions and the deviations.

**D-070 Storage: ZIP on disk + one JSON column.** As designed: the ZIP is the raw layer
(`<app data>/fit/<activityId>.zip`, kept by default), the summary is `activity_fit.data` (JSON) with scalar columns for
status and counts; no per-lap/per-record tables; bytes never go to `raw_payload`. Schema v4 adds `activity_fit` and
`app_flag` without a rebuild (an existing v3 database keeps every row, tested).

**D-071 Downloads are pseudo-tier F.** As specified: a 404, a parse error, a 5xx or a budget stop on a download only
adds F to the failed tiers; A completes on search + detail + workouts. F is not in `REFRESH_TIERS`, has no TTL (the
runner treats it like H: never skipped as "fresh") and the gate never requests it. Downloads wait in a second queue
that runs only when the main one is empty, so paging and detail calls always go first, across pages too.
Consequence: the first tier A refresh after the upgrade also downloads the FITs of the activities of the last 28 days
(one call each, after the calls that complete A, inside the 30-call / 25 s synchronous budget); what does not fit is
picked up by the next refresh.

**D-072 Fetched once.** As specified. "Tried" = `sync_state` status 2xx or 4xx except 429: a 400 is not retried,
429 and 5xx are (planner and `pending_ids` share the rule). A parse failure keeps the ZIP (`parse_error`) and is fixed
offline by `fit reparse`.

**D-073 Historical FIT backfill = job kind `fit`.** As specified (whole plan newest first, budget-limited, chained,
yielding, never auto-started). `fit backfill` and `refresh(scope="fit")` refuse when `fit.download` is false.

**D-074 Parser pure and versioned.** As specified: `fit/parse.py` has no DB, paths or content logging and imports the
SDK lazily (the MCP boot and `context show --offline` never load it, checked). `normalize --all` does not re-parse; it
restores `activity.has_fit` from `activity_fit`.

**D-075 Privacy and size.** As specified. Measured on the synthetic 31-minute interval file (1 870 records, 11 laps):
8.8 KB of JSON with series, 0.1 s to decode.

**D-076 Settings move.** As specified: `fit:` block, `SyncSettings.download_fit` removed. An old `sync.download_fit`
key is ignored (the models allow extra keys) and `doctor` warns about it.

**D-077 Small additions to the FitSummary.** (a) Computed zones (`source: "computed"`) carry `floors_bpm` (the Garmin
zone floors used) instead of `boundaries_bpm`: they are floors, not the device's high boundaries. (b) `device.sensors`
lists only `antplus_device_type` / `ble_device_type` names: `source_type` names the transport (`antplus`, `local`),
not a sensor. (c) `records.power_source` is omitted instead of `null` (the "never null" rule of §5). (d)
`fit.files_mb` in the status is a float with one decimal. (e) `meta.profile_version` comes from the file header
(÷1000 from 22.0, ÷100 before, the SDK's rule). No key was renamed or removed.

**D-078 `workout_rpe` is not scaled by the SDK.** The design expected the SDK to turn a stored 70 into 7.0; in
profile 21.218 the field has scale 1, so the SDK returns 70. `session.rpe` = value ÷ 10 when above 10. `feel` is kept
as stored (0-100: Garmin's five steps 0/25/50/75/100), not mapped to 1-5. To confirm on a real file with an RPE.

**D-079 `fit.store` API: `prepare` + `save`.** The design had `ingest` write the file, parse and upsert, and the
runner call it inside `BEGIN IMMEDIATE`. Decoding inside the transaction would hold the SQLite write lock for the
parse time (seconds for a long ride), blocking every other writer (the gate of another process). The
runner calls `prepare` (write the file, parse; reads only) before `BEGIN` and `save` (row + `has_fit`) inside it,
with `sync_state`; `ingest` = `prepare` + `save` for the CLI and tests. `hr_zones` is the list of the five zone floors,
looked up per sport (`RUNNING`/`CYCLING`/`SWIMMING` zones when Garmin has them, else `DEFAULT`). `parser_version` is
stored for `no_fit` rows too (NULL only for `not_found`), so `fit reparse` does not revisit them forever.

**D-080 `get_activity` lazy fetch.** `_lazy_detail` became `_lazy_fetch(conn, row)`: it now runs also on an activity
that has its detail but no FIT attempt (1 call), skips the download while tier F is in cooldown, and reports
`detail_problem` and `fit_problem` separately (`fit_status` stays `not_downloaded` after a failed download, which is
retried on a later request).

**D-081 Yielding without losing the chain.** Three amendments to the designed yield scheme, found while writing the job tests:
(a) a fit job does not take the lock while `sync_wanted_at` is fresh (it waits, at most 30 s since the flag then goes
stale), and a fit job that yielded is continued even with 0 calls done: otherwise a continuation that wins the race
with the gate yields at once and the chain ends. (b) Refresh and backfill jobs that find the lock busy also set the
flag while they wait (the design said background jobs do not): `fit backfill --background` runs in its own process, so
without it the MCP server's background C/D/E refresh would fail `locked` during the whole chain. (c) A fit job retries
the lock up to 10 times with `sync.lock_wait_seconds` each (the design said 5 s apart), i.e. it waits for a background
refresh of ~60 calls instead of failing `locked`. The flag is cleared by whoever set it; two concurrent waiters may
clear each other's flag, which only costs a later yield.

**D-082 Test fixtures.** `tests/fitgen.py` builds every FIT with `garmin_fit_sdk.Encoder` (no binary committed): an
11-lap interval ride with time_in_zone, a creator device and an HR strap, plus variants (running, developer power
field, timer pause, no positions, session-level zones). The sync tests use a 110-record variant so that a backfill
with ~12 downloads stays fast. `FakeGarmin` serves it for `activity.download` (`no_fit_ids` → 404, `bad_zip_ids` →
random bytes, `gpx_ids` → a ZIP with a `.gpx`).

**D-083 Live findings.** To be filled in after the owner's live run: ZIP member naming and the answer
for multisport children / manual entries / GPX uploads; whether session TSS, TE and training load peak are present;
the meaning of `time_in_hr_zone[0]`; the shape of `left_right_balance`; decode time per file; 429 behaviour of a
100-call fit job at 1.5 s; disk use after the full backfill.

**D-084 Multisport legs (parser version 2).** The full backfill of 2026-11-01 showed that multisport files (IRONMAN
70.3 Jesolo 2024 and 2025, sprint triathlons) arrive as one activity with one `session` per leg (swim, transition,
bike, transition, run), but version 1 summarised zones, dynamics, records and intervals from the first leg only, the
swim: no bike power analysis, no run dynamics, no decoupling, run laps without steps per minute, and intervals across
legs. Version 2 adds per-leg `lap_range`, `zones`, `dynamics`, `records` and `intervals` to each item of `sessions`,
tags laps with `leg` and computes their cadence by the leg's sport, and drops the top-level `intervals` for multisport.
The top-level keys keep their meaning (first leg) so single-sport consumers are unchanged. Legs are split by session
start times rather than `first_lap_index`, which counts dropped empty laps. After upgrading, `garmin-coach fit
reparse` rebuilds every summary of version 1 from the kept ZIPs, without Garmin calls.

## Phase 4: shared profile and key warning (2026-11-13)

**D-085 The profile is shared through a synced folder, not copied by hand.** PLAN §5.1 said to copy `config/` between
machines by hand or keep it in a private git repo. With the coaching state rewritten in every chat and a second
machine in use (a Mac with Claude Desktop), a hand copy diverges within days. Considered: (a) a private git repo
inside `config/` with pull at server start and commit + push after each write; (b) a folder of a sync client the
owner already runs on both machines (Google Drive, personal account). Chosen (b): one user, one machine at a time,
six small text files (seven with `body-log.csv`, amended); no commands to remember, hand edits propagate, and no merge
logic to write and test. The price is hard rule 8, relaxed for these files only (amended: the exception now also
covers weight and body composition, see D-094): the key, the database and the FIT files stay local, and `doctor` still
fails when the repo, the app data dir or the key sit in a synced folder. The link is a one-line pointer file
`<app data>/profile-path` read by `Paths.shared_profile`: it is per machine (the folder has a different path on each
OS), it works for the CLI and the MCP server alike, and nothing has to be written into Claude's config. No environment
variable was added. `settings.yaml` is shared too: it holds no machine-specific value today.

**D-086 `profile link` never merges.** An empty folder receives this machine's files (the CLI asks first, because on
the second machine an empty folder usually means "the sync client has not downloaded it yet"); a folder that already
holds a profile is used as it is. The local files are never deleted: they stay in `<app data>/config/` as the backup
of the day of the link, unread, and `profile link` lists those that differ from the shared ones. `profile unlink`
copies the shared files back (a differing local file is kept as `<name>.bak-<date>`) and removes the pointer; the
shared folder is left untouched.

**D-087 A linked folder that is missing is reported, never created.** When the sync client is not running the folder
does not exist (Windows: no `G:` drive) or cannot be read (macOS). Creating it would start a second, empty
profile exactly where the client will later mount the real one. So `Paths.ensure()` does not create a linked folder;
writes go through `Paths.writable_config_dir()`, which raises `ProfileUnavailable` (the note and state tools answer
with that message, and so does `log_weigh_ins`); `load_inputs` reports one problem instead of four "mancante"; `load_state` reports the state as
not available instead of "no state yet", so the coach does not start a new one; `doctor` fails on it and skips the
per-file checks. The startup check does not backfill an empty cache meanwhile: `sync.backfill_days` lives in the
shared `settings.yaml`, and loading the default year instead of the configured history would be a silent surprise. Settings are
read once per process: after the folder comes back, the server must be restarted to pick up `settings.yaml`.

**D-088 Conflict copies are detected by name, not resolved.** A sync client that receives two versions of a file keeps
both under a second name: `name (1).ext` (Google Drive), `name (conflicted copy ...).ext` (Dropbox), `name-HOST.ext`
(OneDrive), `name 2.ext` (iCloud). `profile.conflict_copies` lists the files of a linked folder whose name is a profile
file's stem followed by a space, `(`, `-` or `_` and the same extension; `.bak-*`, `.tmp` and `*.example.*` do not
match. They are shown by `doctor` (warning), `status`, `get_sync_status.profile.conflicts`, `profile show` and as a
brief flag. The program cannot know which version the owner wants, so it does not choose. The state file is still
written through a `.tmp` file next to it and `os.replace`: the temporary file lives for milliseconds and must be on
the same volume as the target. To verify live: that the replace is atomic on the Drive volume of both machines.

**D-089 Key expiry warning from the file's age.** PLAN Phase 4.2 planned to store the key's date at `doctor` time. The
key file's modification time is already used by `doctor` and `status` and needs no extra state: `secrets.key_warning`
returns a line above 350 days. It is in `status`, in `get_sync_status.key_warning` and in every data tool reply (the
brief included) as `key_warning`, added in `_reply` next to the missing-key error. It is not a brief flag: the pack
builder stays independent of the machine's key file, so the golden tests do not depend on it. A key copied by hand to
the second machine gets a new modification time there, so that machine warns later than the first: the first one to
warn is right.

**D-090 The coaching rules reach Claude Desktop too.** The /coach skill holds the rules that make the coach useful
across chats (read and confirm the coaching state, record it once at the end, what never goes into it, FIT session
analysis, the warnings about data, key and profile folder). Claude Desktop has no skills: it only saw the short server
instructions, the five prompts and the six-line Project text of Phase 2. Now: `coach-instructions.md.j2` (the
`instructions` pack, in the owner's `advice_language`) carries the full rules, mirrored from SKILL.md without the
Claude Code-only parts (`$ARGUMENTS`, `/coach` arguments, the one-off migration from `coach-notes.md`); the server
instructions tell a client that was not given the rules to read them with `get_context_pack(name="instructions")`;
every prompt carries the same pointer, and `daily_checkin`, `weekly_review` and `plan_week` name the FIT analysis and
the state writes. The Project text grows from ~450 to ~1 500 tokens, read once per chat (amended: about 2 700 tokens
since D-101 (e), with the body-log and answer-style rules). To keep the two copies in
step, `tests/test_context.py` checks that every tool the skill names, and a list of reply fields, appear in both
languages of the template. A single source (the skill reading the pack) was considered and rejected: the skill would
cost one more tool call per chat and Claude Code would lose the rules while the server is down.

**D-091 No `.mcpb` bundle.** PLAN 4.1b planned `garmin-coach build-mcpb` for a one-click install on the Mac. The bundle
would still need the cloned repo, `uv`, the key file and the profile link, so it saves only the
`install claude-desktop` command, which already writes absolute paths and works on macOS; a self-contained bundle
would have to ship a Python environment per platform. Skipped; reconsider only if the server ever runs without the
repo.

## Scope: optional items dropped (2026-11-13)

**D-092 No nutrition, no ChatGPT workflow, no browser tunnel.** Three optional items of PLAN Phases 5 and 6 are closed
by the owner's decision. Nutrition: the owner does not log food in Garmin Connect and does not plan to, so the food-log
endpoint (#24) would always return nothing; `optional_endpoints.nutrition` stays `false` and the packs get no nutrition
section. The endpoint stays in the catalogue: it costs no call while the flag is off. ChatGPT: no longer used, so
`context export --clipboard` is not built; `context export --zip` already exists and stays, since it is only the
rendered packs. Tunnel: no Cloudflare Tunnel and no remote connector, neither for ChatGPT nor for claude.ai in the
browser; the Mac reaches the server from Claude Desktop over stdio. `mcp --http` stays as built in Phase 3, bound to
`127.0.0.1`. Still optional and open: hydration and SpO2 in the packs, and the local dashboard.

## Phase 6: local dashboard (2026-11-13)

**D-093 A static page that reads the data, not a dashboard server.** PLAN Phase 6 offered Streamlit or a static page
from `context.json`. The owner asked for a page that "tells me something I don't know" next to the coaching chat.
Chosen: one self-contained HTML file at `<app data>/dashboard/index.html`, built by `dashboard/` from the cache
(not from `context.json`, which holds 4 weeks: the page needs three years of daily series and the whole CTL history),
with the same load functions as the packs. No server, no dependency, no CDN: inline SVG charts and a small script,
so it opens offline, in both themes, at phone width. What makes it more than charts is `insights.py`: rule-based
findings in four groups (strong, declining, focus, watch) plus patterns from the athlete's own history, each quoting
its numbers and sample size, thresholds written down in docs/DASHBOARD.md. An LLM is not used to write them: the
same numbers must give the same sentences, and the chat is where interpretation happens; `open_dashboard` returns the
findings to the coach, and the page's «Chiedi al coach» buttons copy a finding into the chat. The target-event view
compares the current season with past editions of the same race at the same number of days out, the comparison the
owner cannot get from Garmin Connect. Rebuilt after every sync only once the owner created it (`auto_update`), so a
sync never writes a file nobody asked for. Not in the shared profile folder: it holds health data, like the database.

## Phase 7: body log (2026-12-08..09, docs/BODY.md)

**D-094 Body data lives in a profile file, not in Withings, Garmin or the cache.** The owner weighs on a Withings Body
Fit. Withings' free API is closed to accounts created after 2026-10-12 (the owner's dates from 2026-12-07) unless
they pay for Withings+, so the sibling project `withings-coach` is suspended. Garmin cannot be the store: the
Personal API is read-only, and writing weigh-ins by program needs the unofficial account login (rejected: hard rules
2 and 4). The SQLite cache cannot be the store either: it is per machine and rebuilt from Garmin's raw payloads.
Chosen: `body-log.csv` in the profile folder (`PROFILE_FILES`), shared between the two machines like the other
personal files. garmin-coach never contacts Withings: the owner's assistant reads the Withings website with its own
browser tool in the chat, or the owner imports Withings' free data export (`body import weight.csv`); misread values
are bounded by the ranges, the outlier guard (D-098), the old → new report of every overwrite and hand correction.

**D-095 CSV with keyed rows, merge by union, tolerant reading.** Not YAML (a spreadsheet cannot open it) nor FIT files
(not editable). A row is keyed by date and time; a second copy of the file (a sync conflict, a backup, an import)
merges by union, so nothing is lost. The owner may edit the file in a spreadsheet: `;` and decimal commas, DD/MM/YYYY,
shuffled or unknown columns are read; a row that cannot be read is reported and written back unchanged; a file
whose header cannot be used is never overwritten. Two readings within 0.05 kg on the same day are one weigh-in when
one has no time, or when their times are within 2 minutes **and they come from different sources** (the same
reading from the chat and from the export); two timed readings of one source stay two (stepping on the scale twice
in a row, seen in the owner's export). Every version written is also copied to `<app data>/backups/` (20 kept), so
the newest backup always equals the log and a deleted log can be restored.
Amendment (2026-12-09, final review of Phase 7; the rules are in docs/BODY.md, Merge and Writing). (a) The `source`
alone is not a change: the same weigh-in recorded from the chat and found again in the export stays `unchanged`; the
source follows an incoming row only when a measure or an unknown column changes, and a change of the note or of the
time alone keeps it (D-101). (b) `time` is `HH:MM` or `HH:MM:SS`, stored as the source gives it (the export's
`07:31:00` stays so, the Garmin import writes seconds). A migration rule makes a reading stored with and without
seconds one weigh-in, in both directions: same source, same minute, same weight; the time with seconds is kept and the
replay is `unchanged`. (c) Among several candidates of the second rule the closest one merges (exact weight, then the
nearest time, then the nearest weight), not the first found; inside one batch a stored row already matched through the
migration rule or the second rule is not a candidate for another incoming row with a different time, so two weigh-ins
of one import stay two. (d) Precision: a value given with fewer decimals is the same reading when it equals the stored
value correctly rounded to those decimals (half away from zero); a whole number is a correction. Before, a less precise
reading ("72.4" for a stored 72.43) overwrote the more precise one. (e) Importing a copy of the log is fill-only by
default (new weigh-ins, empty values filled, a differing value kept and listed, the source never changed): importing a
conflict copy used to overwrite later corrections; `--overwrite` restores the old behaviour. (f) `body restore` without
a name puts back the newest copy that differs from the log, i.e. the state before the last write, and can itself be
undone (it was a no-op that said "restored"). (g) Backup names are in UTC (`…-HHMMSSZ`, old local-time names are still
read); beyond the newest `body.backups` copies the last copy of each of the previous 30 days is kept, so a bad write
noticed a month later can still be undone. (h) A file saved by Excel as Windows-1252 «CSV» is read as such and saved
as UTF-8 by the next write; before, the whole log was unreadable. (i) Seen once while running the suite on Windows:
replacing the log failed with PermissionError under concurrent writers and readers of one process (something else had
the file open for a moment, as an antivirus or the shared folder's sync client does); readers now wait on the same
thread lock, and the atomic write retries the replace with exponential backoff for about 2 seconds before giving up.

**D-096 No table, no migration; outside the metrics fingerprint.** Ten years of weigh-ins are under 4 000 rows, so the
file is parsed on demand (`load_inputs`, once per pack) like `athlete.yaml`: there is no second copy to keep in step.
The `weight` table keeps holding only what Garmin returns. `metrics_daily` does not depend on the log, so the log is
not in `builder.METRICS_INPUTS` (D-065 extended): writing it never forces a metrics recompute, and the packs, built
on demand, always read the current file.

**D-097 One source at a time for weight.** `body.weigh_ins` is the only accessor: the log when it has a valid row
(whatever the requested range), else Garmin's weigh-ins, else the weight of `athlete.yaml`. No merging across
sources: a Garmin weigh-in next to the log's would make two rows of one weigh-in, or a trend that jumps between two
scales. With the log as source `get_weight` skips the freshness gate: no Garmin call for a local file.
Amendment (2026-12-09): the first row written to the log makes it the source of every trend, so a Garmin weigh-in not
yet in the log disappears from them. With Garmin as the source and an empty log the coach tells the athlete to run
`garmin-coach body import --from-garmin` before the first weigh-in is recorded (docs/BODY.md, Filling it).

**D-098 The outlier reference counts excluded days and only the last 14 days.** The first design compared each weight with
the median of the previous 7 *accepted* days. Written that way, a real change of more than 3 % (back from a holiday,
a cut for a race) would be excluded for good, since the reference would never move. The reference is the median of
the previous 7 representative weights of the last 14 days, excluded ones included: one wrong reading cannot move a
median of 7, and a lasting change is accepted again from the 5th weigh-in. With fewer than 3 weights in the
reference there is no guard, so a weigh-in after a long gap is always accepted.

**D-099 `log_weigh_ins`: all or nothing, one source per call, replaced values first.** The third write tool, local
file only like the other two. (a) One invalid entry writes nothing and the answer lists every bad entry in `invalid`
(index, field, reason): after a partial write the model would not know what to send again, while resending a whole
batch is safe because the merge is idempotent. (b) `source` belongs to the call and is `manual` or `withings`; a
`source` key inside an entry is refused, so a row cannot be labelled `garmin` or `withings-export` through
the tool; only the importers and `body add --source` write those. (c) The answer departs from the first design of the tool: `rows` carries each row's `status` and `changes`
(column → [old, new]) with the updated rows first, because the cap of 20 must never drop a replaced value the coach
has to read back; `rows_more` and a `note` say what is not listed. (d) "The last weigh-in" means the same
everywhere, the newest row as recorded: `last_weigh_in` here, `body.last` in the brief, `body_log.last` in the
status. The trends use something else, the accepted morning representative of each day, so the "old weigh-in" flag
is raised on the last accepted day. (e) The answer is a plain dict, not `_reply`: found in review, a missing Garmin
key added `error` to a write that had succeeded.
Amendment (2026-12-09): no MCP tool deletes or restores, and the coach never runs `body remove` or `body restore`:
when a write did not do what was expected it tells the athlete what was written and which command puts the log back
(D-101 (g)). A reply with an `error` and no `invalid` (an unreadable log, a busy lock) is said as it is, not resent.
Amendment (2026-12-09): `entries` accept the input-only key `water_kg`. The scale's website shows body water in kg,
the log keeps `water_pct`, and the coach may not compute: the program converts it with the export's formula
(`water_kg / weight × 100`, same rounding), so the same weigh-in from the chat and from the export is `unchanged`.
The file keeps one format (no new column). Lean mass is not accepted: it is derived from the fat mass, so it is not
stored and the refusal says so.

**D-100 Dashboard weight card: watts per kilo at today's FTP, and what its findings leave out.** The first design asked
for watts per kilo now, 28 days, 90 days and a year ago, and for a "strong" finding when it rose by 2 % over 90 days
"with FTP unchanged or higher". `athlete.yaml` holds one FTP and the date it was set, no history, so the FTP of a
past date is unknown. (a) Every column of the table divides **today's** FTP by that day's trend weight: the row shows
what the change in weight alone did to W/kg, and the card says so. (b) The finding is raised only when `ftp_date` is
empty or not inside the 90 days: an FTP set inside the window says nothing about the FTP before it, so "unchanged or
higher" cannot be checked; an FTP without a date is taken as unchanged, which is an assumption. (c) No praise
during a loss the page warns about, which would pull the other way: the W/kg strength is not raised while the "fast
loss" or the "lean share" watch item is, and "less fat, lean mass stable" is not raised while either is (amended
2026-12-09: the fat-loss strength is never shown beside the lean item). (d) A
column's weight is the trend as of that day and is empty when no weigh-in was accepted in the 10 days before it
(`BODY_TREND_MAX_AGE_DAYS`, set to the flag's `OLD_WEIGH_IN_DAYS`): a trend that old is not that day's weight, so
with a stale log "today" is empty too while the card still shows the last weigh-in and the trend with its date. One
limit for both, found in review: with 14 days here and 10 there, the page praised a W/kg it called out of date. (e) Of the brief's
weight flags only fast loss, lean share of a loss and the old weigh-in (the latter only for the body log and with
the target event within 8 weeks, as planned) are findings; gain, fluid swing and excluded readings stay data on the
card. (f) The page is not rebuilt by a weigh-in (`log_weigh_ins` writes a profile file and touches nothing else): it
shows at the next `dashboard` / `open_dashboard` call, or after a sync that stored new data when
`dashboard.auto_update` is on and the page exists. (g) A strength in weight is never the summary's "punto forte",
like health and consistency. (h) From the independent review of 2026-12-08: a rest day of the weight pattern needs a
`metrics_daily` row (a log longer than Garmin's history made every earlier day a rest day); the pattern's sentence
explains a difference only when there is one (0.2 kg between hard and rest days); an excluded reading does not
stretch the weight chart's axis; a lean share above 100 % of a loss (fat up, weight down) is said in words, in the
brief's flag too; `tests/dom_stub.js` runs the page's script, which `node --check` never did.
Amendment (2026-12-09, final review; formulas in docs/METRICS.md). (i) The weight change and its fat / lean split used
to come from different weigh-ins, so the change and its split did not add up and the 28-day pack could say
«103% massa magra». `change` now takes `fat_kg` and `lean_kg` from the 28-day means
of the morning weigh-ins of the two composition windows, and `weight_kg` is their sum; it exists when |`weight_kg`| is
at least 1.0 kg, and `fat_share` / `lean_share` only when both differences have the sign of the total. The lean warning
(brief flag and dashboard item) is raised when the weight is down and `lean_share` is at least 0.40, or the weight is
down with the fat mass up (no share is quoted, the two changes in kg are). (j) One rounding rule for every body number
shown: half away from zero on the shortest decimal form (`context/fmt.half_up`, the Jinja filter `dec`, `n_it`, the
page's `nf`), because the brief and the dashboard rounded the same value differently; 70.05 is now 70.1 everywhere and
a zero carries no sign. (k) The packs and the page word «1 pesata» and the table of the 28-day pack has a `Giorni` column and
a footnote on what a day's weight is.

**D-101 Notes on weigh-ins: free text that explains, never excludes.** The owner weighed almost a kilo more the
morning after a pizza and asked to keep the reason with the weigh-in, and perhaps whether he was clothed or had been
to the toilet. The `note` column existed since 7.1a but nothing read it. (a) No fixed fields: "clothed" and "toilet"
as columns would have to be dictated at every weigh-in and Withings does not give them; the usual conditions are a
coach note written once, and `note` holds only what was different that day, in the athlete's words. (b) A note
never excludes a weigh-in and never changes a metric: a kilo of water moves the trend by about a seventh of it, the
outlier guard covers 3 %, and a manual "do not count this" would become a way to drop unwelcome numbers. (c) The
summary gains `unexplained`: this morning's weigh-in, without a note, unusually far from the last mornings
(docs/METRICS.md). The fluid-swing flag needs two consecutive mornings 1.5 % apart and would have missed the owner's
own case (+1.3 %). The brief shows it as a line of the body section and the coach asks, once in the conversation.
(d) The answer is recorded with `log_weigh_ins`, sending back the `date`, `time` and `weight_kg` of `unexplained`
exactly as they are plus `note`: the same key, so merge rule 1 (docs/BODY.md, Merge) updates that row and no other. The one change to the
merge: when only the note changes, the stored `source` stays (a Withings reading explained in the chat is still a
Withings reading); this holds for the importers too (an export that only adds its comment to a row recorded from the
chat leaves the source). A note cannot be cleared from the chat. (e) Budgets: the brief's body section 180 tokens
(was 150), the instructions pack 2 500 (was 2 100; Italian about 2 400). The owner prefers complete rules to a tight
budget: the limit is raised when a rule needs it, and no rule is cut to fit. (f) What the independent review of
2026-12-09 changed, all of it in the definition of `unexplained` and in how the answer is sent. It was "today or
yesterday, 1.0 % from the trend of the days before, any source, answered with date and weight without a time".
Only the body log: answering for a Garmin weigh-in created `body-log.csv` with one row, which then replaced Garmin's
52 weigh-ins as the source of every trend (D-097). The time is sent back: without it the note went to another
weigh-in of the day (an untimed one, a night reading) and overwrote its weight, or, with a weight the coach had
rounded, made a new row. The median of the last three mornings instead of the trend: the smoothed trend lags a loss
of 0.5 kg a week by most of the threshold (the question would come on one day in three during a cut), and after a
gap it is weeks old. The athlete's own noise in the threshold. Mornings only, as the fluid-swing flag already was.
Today only: nothing records that the coach asked, so yesterday's question came back in every conversation. The page
and the brief name the time of the weigh-in each line is about: the note shown is the newest weigh-in's, the
question is about the morning one. (g) From the second round: days with a note are left out of the athlete's
"usual" deviations (three noted pizzas in a month hid the fourth); the brief's line gives the difference and the
median with two decimals so the numbers add up, and names the day instead of "this morning" (a past-date brief);
the rule says that only weigh-ins of the body log carry a note (the tool description still invited one for a
Garmin weigh-in), and what to do when the row does not come back as expected. First wording: other values changed → send the
old values back; `added` → the athlete removes the row (it sent `body remove` at a row whose values had merely
changed, which would have deleted a real weigh-in). Corrected by the amendment below.
Amendment (2026-12-09, final review). (h) "Send the old values back" was unsafe: the coach could overwrite a real
weigh-in with a value it had misread. The rule now: if a note comes back with other values changed, or as an `added`
row, the coach does not try to undo it; it tells the athlete what was written and that `garmin-coach body restore`
puts the log back (it never runs it). Two rules were missing and are added: to add a note to a weigh-in already in the
log the coach sends `date`, `time` and `weight_kg` exactly as `get_weight` (or `unexplained`) gives them, with the
`note` and `source="manual"`; and the numbers of the weigh-in «senza nota» are shown as stored, the others by the one
rounding rule of D-100 (j). The instructions' limit went from 2 500 to 2 800 tokens (Italian 2 690, English 2 557) for
the new rules, which the mirror test now guards too (the note rule, "exactly what was written", "puts the log back",
an error without `invalid`); the two limits on the length of a reply («tre o quattro righe» on the dashboard, «in una
riga» for the confirmation of a weigh-in) are gone, as D-102 asks. (The retry of the replace on Windows, formerly
here, is D-095 (i).)

**D-102 The coach answers with complete, well-articulated messages.** The rules ended with "Rispondi in italiano, in
modo diretto e concreto", the check-in prompt asked for the reason "in poche righe", and the owner found the coach
cold and terse (2026-12-09): he prefers every relevant piece of information, and some more, to a tight answer. The
skill (rule 5), both branches of the instructions pack and the MCP prompts now ask for complete, well-articulated
messages: the reasoning behind each piece of advice, the data it rests on with the numbers, the useful observations
nobody asked for, in the tone of a coach who knows the athlete (direct but not cold, never telegraphic). The mirror
test guards the phrases of the style rule ("well-articulated", "never telegraphic", "explain the reasoning", "did not
ask") in the skill and in both branches of the instructions, and a separate test the same phrases in the MCP prompts
(`answer`, both languages). The same preference applies to the rules themselves: the instructions' token limit
(2 500) is raised when a rule needs it, and no rule is cut to fit (D-101 (e)).

**D-103 FIT export to Garmin Connect is deferred, not built.** The design offered, as an optional last phase, `garmin-coach
body export-fit`: FIT `weight` files generated from the log (one `weight_scale` message per weigh-in, with the
`garmin_fit_sdk` encoder the tests already use), for the athlete to upload by hand on Garmin Connect's import page, so
that the composition reaches Garmin too. The owner decided at the close of Phase 7 (2026-12-09) not to build it. Nothing
in garmin-coach needs it: the coach, the packs and the dashboard read the body log, not Garmin's weigh-ins. And Garmin
Connect's import page has not been tried with a weight file (open question Q4: does it accept one, show the
composition, take several messages in one file). The design stays in docs/BODY.md, section "Deferred: FIT
export", with the field map and the warning about the five weight-only weigh-ins already in Garmin. Rule kept if it is
ever built: garmin-coach **generates** the files and **never uploads** them (hard rule 2 unchanged; the Personal API is
read-only and the unofficial login stays rejected, D-094), and Q4 is answered first, by hand, with one file.
