# Control and planning diagnostics

## Recovery verification

`physical_verified` requires power reports newer than the verification request.
Neutral verification requires an in-band battery reading; restored local behaviour
requires three distinct battery source reports, fresh import power, Remote EMS OFF,
and Maximum Self Consumption readback. HTTP polls of the same cached report do not
count as independent samples. HA `last_reported` is preferred to `last_updated` so
unchanged values can still demonstrate a live source.

### Source-report transport correction (16 October, R4)

**Deployed to HpeNas on 16 October as release `6c5de19`; sustained natural-operation
efficacy remains under observation.** See [release evidence](2026-10-16_R4_R10_RELEASE.md).
On the inspected HA **2026.8.1**, `StateMachine.async_set_internal()` updates an
unchanged state's `last_reported` but does not invalidate its cached `_as_dict`,
`as_dict_json` or `json_fragment`. Both single-entity and bulk state REST views
serve `as_dict_json`. Consequently REST can return an old report timestamp even
though the integration and HA state machine continue reporting unchanged values.

The installed Sigen **1.2.7.3** coordinator reads new device data and invokes
`CoordinatorEntity._handle_coordinator_update()` / `async_write_ha_state()`; the
inspected sensor path does not suppress unchanged power values. A separate-process
test using the installed HA state machine reproduced fresh `state_reported` with
stale serialized time. Read-only live pairs at **11:15:14 and 11:15:19 UTC** show
zero grid export's direct source time advancing while REST stays at **11:15:09**.
At **11:20:48 UTC**, unchanged MSC mode has a **3,168.041 s** REST/direct report
discrepancy. These identify a timestamp-delivery defect; historical R4 attempts
without direct-state captures cannot establish whether every missed report was
serialization-related or whether additional source outages also occurred.

`HaClient.get_states()` now renders the requested entities through HA's read-only
`POST /api/template`, reading `state`, required metadata and the three timestamps directly
from the State fields. It never serializes `State.as_dict()` or supplies `now()` as
source time. This replaces one bulk state GET with one bounded read-only render;
it does not cause a device refresh, service call or new polling job. Missing entities
remain missing; malformed/failed renders use the existing bounded retries and raise
`HaError`, without silently falling back to known-stale REST serialization.

Batch metadata is limited to `unit_of_measurement`, select `options`, and number
`min`/`max`/`step`. The first deployment exposed datetime-valued Mercedes attributes
that HA's template JSON filter cannot serialize; unrelated attributes are excluded
instead of allowing them to break EV collection and planning. A read-only live
check of the corrected client returned all 13 requested EV/capability entities,
including the rated-capacity unit and mode options. The regression renders native
datetime-valued attributes and verifies that required control metadata survives.

Physical verification still requires post-request source evidence and three distinct
battery reports. Frozen, missing, pre-request and future report times cannot pass
merely because template requests succeed. Single-entity reads used for ordinary
acknowledgments retain their existing state-change semantics. No timeout, neutral
band, OFF/recovery behavior, integration overlay or HA runtime file is changed.

Verification on 16 October: **48 focused tests passed** with networking disabled.
Jinja-rendered HTTP/controller regressions cover advancing unchanged-zero reports,
duplicate reports counting once, pre-request/missing/future source rejection, and
bounded HTTP/JSON/shape failures without cached-REST fallback. The final cumulative
gate passed **865 tests**, lint, typecheck (39 source files) and frontend build, in
that order. Separate read-only live requests exercised the exact corrected client
against HA; no controller/service was started for that validation.

Correct configuration alone does not complete action recovery. Normal LOCAL_MSC
ticks retain their no-write steady-state path. A neutral timeout still restores
limits and attempts OFF, records an unverified attempt, and enters existing recovery.
Later fresh local behaviour can complete recovery without rewriting the original
timeout. Read/ack exceptions also trigger a separately bounded best-effort OFF.

Each attempt has an ID and a monotonic elapsed timeline, with UTC timestamps,
phase sequence, acknowledgements, first/qualifying power observations, source ages,
timeouts and completion. Phase events are committed as they happen so an interrupted
attempt remains visible. Diagnostic sink failures are logged and do not interrupt
the control transaction. Legacy string entity-readback fields remain for API
compatibility; use the typed `verification` object in physical evidence instead.
Diagnostic writes fail immediately on SQLite writer contention rather than
spending a control deadline waiting for the database lock.

### Local-verification observation and streak diagnostics (14 October)

Local recovery now emits `local_observation` for a distinct battery/grid source
report or a changed mode/ownership/rejection/sample-count state. Repeated polls
of the same report and predicate state do not emit additional observations.
`local_streak_reset` separately identifies a nonzero qualifying streak reset
by rejection. The existing `BatteryCommandEvent` ledger and attempt/sequence
timeline carry both events; no additional datastore or HA request is involved.

Evidence includes source timestamps/ages, freshness predicates, mode/Remote EMS,
all rejection reasons, `qualifying`, `sample_counted`, `samples_before`, `samples`,
`required_samples`, `streak_reset`, total `streak_resets`, per-phase completed
`read_durations_ms`, local `verification_elapsed_ms` and
`deadline_remaining_seconds`. A Remote-EMS rejection marks unread physical
fields unknown rather than copying previous power into the new observation.
`power_observed_this_iteration` distinguishes a current physical read from
last-completed evidence retained during a subsequent pending read.

Additional observation/reset events share a **256-event cap per local
verification**. `diagnostic_events_emitted` / `diagnostic_events_suppressed`
remain in memory even after the cap; terminal success and timeout retain the
latest snapshot and counters. Both timeout paths expose zero remaining time;
outer read timeouts retain the pending phase and completed phase timings.
Pending/new reads never count as successful samples.

This is diagnostic-only: the predicate, three distinct-sample requirement,
deadlines, poll sleeps, serialized reads and cleanup/recovery behavior are
unchanged. Existing sink-failure and zero-writer-wait isolation still applies.
The implementation is deployed (15 Oct UTC / 15–16 Oct CEST); it does not
resolve the source-report failures. See
[deployment and live recovery evidence](2026-10-15_R4_R5_RELEASE.md).

Verification on 14 October: focused network-disabled controller/diagnostic
tests **105 passed**. The complete gate ran in order: `make test` **826 passed**,
`make lint` passed, `make typecheck` passed (39 source files), `make fe-build`
passed. Regressions cover persisted reset/recovery, cached-report deduplication,
predicate changes without new reports, exact rejection causes, capped
success/timeout tails and hanging reads in all three local phases. Existing
diagnostic-sink failure, database contention and fail-safe cleanup tests pass.

### Same-mode slot handoff (R5)

`HANDOFF` outcomes link a completed predecessor to its successor action ID.
Pending evidence has `continuation_pending=true`; a verified successor records
`continued_remote=true` and `local_restored=false`. These are not `RESTORE`
events and do not advance `last_fallback_at` or verified-local recovery evidence.
The successor's existing intent JSON retains `continued_from_action_id`.

The feature is deployed, with natural handoff efficacy pending observation
after the recovered R4 episode. It uses the existing single actuator
lock, per-slot ledger, authorization and physical verification. No new lifecycle
status, table, background worker or control setting is required. Unsuitable
continuation restores normally; an interrupted transfer leaves the successor
`STARTING`, handled by existing reconciliation.

Verification on 14 October: **841 full-suite tests passed**; the **15** new
continuation regressions pass with networking disabled, followed by passing
lint, typecheck (39 source files) and frontend build. Tests exercise real
controller/lifecycle code with fake HA: charge/export power updates without
Standby or remote toggles; separate slot accounting; same-slot refresh;
normal final-period stop; unsuitable/blocked plans; changed live mode/remote
state or hard meter limit; failed response; serialized concurrent ticks; and
interrupted `STARTING` reconciliation.

## Read-only API

- `/api/control/events?action_id=...&limit=100`: newest-first action evidence;
  omit action ID to include unowned recovery. Pass `next_cursor` as `before`.
- `/api/diagnostics?limit=100`: provider health, current/latest solver episode,
  and exceptional operational events. Pass its integer `next_cursor` as `before`.
- `/api/runs`: per-run `safety.solver_diagnostics` contains all solve stages.

All endpoints use the application's existing authentication middleware. Event
pagination uses stable tie-breakers. Diagnostic records are independent of raw
container logs and plan cleanup; SQLite schema 6 adds two tables without deleting
existing history.

Scheduler records distinguish max-instance skips from misfires. Skip evidence
contains all scheduled times, overlapping run start/elapsed time and current
control action/phase. Recovery records include run end/duration. The 30-second
control cadence, independent heartbeat, and single-writer locks are unchanged.

## Provider health and PV cache

Pstryk price/meter health counts failed refreshes (not individual HTTP retries),
preserves last successful coverage on failure, and records the first recovery.
Bootstrap refreshes also contribute to this refresh count. No raw provider payload
or credential is included. Current interval coverage is reported independently of
fetch age; a settlement feed normally ends before the current hour.

Forecast.Solar normalized per-plane points are cached in SQLite, keyed by a hash of
geometry and configured timezone. Refresh is at most once per 30 minutes per plane;
429 `Retry-After` can extend that interval. Cached data expires after one hour, even
if a longer provider backoff is still active. Replanning reuses this cache without
slowing any telemetry/control job. Provider health distinguishes fresh/cached/stale
data and coverage. This is data availability, not control authorization.

Missing planes or inconsistent plane coverage yield low confidence. Local provider
timestamps use response timezone metadata, falling back to the configured site
timezone; ambiguous/nonexistent offset-free DST hours are rejected. Forecast errors
log sanitized provider identifiers and error codes rather than coordinate URLs.

## Solver diagnostics and offline replay

Every solve stage records its time budget, start/end, elapsed time, model size,
problem/solution status, native HiGHS version/termination/bound/gap where available,
and incumbent. Readiness, economic search, and fixed-EV recovery remain separate.
`optimality_scope` distinguishes a joint solve from an optimal battery solve under
a feasible fixed EV schedule. Admission still requires an optimal final solve.

Native off/full/final-partial EV cases also supply weighted charge/discharge
caps to strengthen the joint MILP relaxation without changing integer
feasibility or the candidate set. See [the measured formulation change](SOLVER_NATIVE_BOUNDS.md).

Timeout episodes survive restart and close only after an optimal actionable plan
is persisted. Exceptional events retain their stage summaries after runs expire.
The latest timeout's normalized inputs overwrite one bounded `solver_replay`
snapshot in the existing private SQLite database. These inputs are deliberately
excluded from the API. Replay an offline database copy in the dev image:

```bash
docker compose -f compose.dev.yml run --rm --no-deps \
  -v "$PWD/tools:/app/tools:ro" -v /path/to/offline-copy:/replay:ro \
  app python tools/replay_solver_episode.py /replay/energy_optimizer.sqlite
```

The replay opens SQLite read-only, uses the 60-second production solver budget,
and never starts the service, HA, MQTT, or control jobs. Compare elapsed time and
stage status across revisions before tuning the formulation. PuLP 4 uses
problem-owned variables and explicit `LpSolveStats`: a feasible incumbent with a
time, gap, node, or other non-optimal stop status never authorizes control. CBC is
installed through the `pulp[cbc]` extra and invoked with `COIN_CMD`.
