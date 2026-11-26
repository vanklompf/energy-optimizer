# Control and planning diagnostics

## PV-first source replacement (26 November 2026)

Permanent `pv_first_charge_context` diagnostic events preserve the action's
effective limits, efficiency assumption, current-hour forecasts and up to five
preceding minute-collector samples, even after normal forecast/run expiry.
PV-first charge MONITOR/rejection snapshots include a versioned `pv_first_charge`
source-balance model alongside the existing raw powers, limits, cutoffs and native
source timestamps. This permits stable-target comparisons of PV rise, battery
tracking, household demand and net grid response over days/weeks without a new
poller or control gate. Missing evidence stays missing; modeled balances are not
meter-grade source attribution or proof of curtailed PV. See the
[production review method](PV_FIRST_CHARGING.md#durable-observation-and-review).

## Recovery verification

### Current transition behavior

Recovery is **OFF-first**: acknowledge Remote EMS OFF, select dormant Standby,
restore the explicit local limits/cutoffs, then verify local behavior from three
distinct fresh battery reports and fresh import evidence. There is no recovery
neutral wait. Unacknowledged OFF still receives a bounded best-effort OFF, but no
mode or limit writes follow until OFF is acknowledged on a later attempt. Entry
and direction reversal still require Standby-neutral. The historical R4 transport
and diagnostic implementation records below predate this ordering change.

Command entry/update evidence uses `command_verified`; fallback uses
`recovery_verified`. A failed `ENTRY` has `verified=false` even when its embedded
recovery succeeds. Its `verification.command` retains the final response predicate,
commanded/minimum power, sample count, values and source timestamps. `RESTORE` can
reuse this verified recovery; the attempt ID links both outcomes without a second
OFF/limit-write/physical-verification cycle.

`command_observation` records distinct source reports or changed predicates, capped
at 256 observations per command. Three qualifying **increasing** battery source
timestamps are required. A repeated source is counted once; pre-write, future,
missing and stale power times do not prove response. Settling is bounded by the
existing physical verification deadline, including a pending HA read. Charge entry
uses the monitor's `charge_observation_reason` in both charging strategies.
An unchanged zero on the unused grid direction may predate the telemetry age
limit; its source timestamp must still be present and not in the future. Battery
power and nonzero grid flow retain strict age and post-command checks.

Command timeout evidence retains `last_sample_rejection` and `deadline_phase`.
An observation-loop deadline preserves the last physical rejection; only an
outstanding HA physical read receives `command_read_deadline_expired`.
`export_command_response_lost` distinguishes lost battery command tracking from
maintained discharge absorbed by household load. Both still restore locally;
physical response loss retains failure/backoff semantics.

With a managed Gateway reserve, `backup_reserve_readback` retains expected/observed
SoC and native source time; a write acknowledgement or idle battery is insufficient.
`/api/status` exposes `battery_control.reserve_policy`, recalculating observed
reserve freshness at response time. See [Backup reserve](BACKUP_RESERVE.md).

Power observations include grid export, load, PV, SoC, command mode, displayed
limits/cutoffs and all available physical source times. `MONITOR` guards that reject
before the ordinary flow predicate retain a rejection snapshot and each entity's
native report/update times before cleanup. Missing evidence remains missing.

### Response-loss and native-ceiling evidence (13 November source change)

Control predicates, timeouts, cadence, backoff and OFF-first cleanup are unchanged.
Installed-source and startup verification are recorded below; natural incident-path
efficacy remains to be observed.

- Forced-command monitoring reads the displayed charge/discharge limits and both
  cutoffs in its existing HA batch. Every ordinary/rejected snapshot includes those
  values, Backup reserve, native per-entity report/update times and
  `raw_power_balance_residual_kw = import - export + PV - load - battery` (battery
  positive for charging). This uncorrected residual is diagnostic only: unsynchronised
  sources, losses and routing can contribute; it is not a meter/billing measurement.
  Missing/nonfinite numeric evidence stays null and cannot waive a guard.
- A failed physical monitor adds a `DIAGNOSTIC` event with
  `phase=response_incident`: rejection snapshot, up to four preceding MONITOR
  snapshots/event IDs and `recovery_action_id`. Read RESTORE events on that action
  for cleanup evidence. The bounded bundle uses the existing durable ledger,
  including across container replacement, without a new datastore or poller.
- After a failed action, the first verified same-policy re-entry adds
  `phase=response_readmission`, linking failed and verified action IDs. No-write
  backoff cancellations are skipped; another verified same-policy action stops the
  linkage. This is observed re-admission, not a causal fix or guaranteed future
  command tracking. Diagnostic writes use zero writer-wait and failures cannot
  prevent cleanup or activation.
- Native `pv_export_observation` retains the same detailed snapshot, elapsed
  verification time, SoC-minus-cutoff, 0.1% register resolution and the exact existing
  comparison tolerance. `settling` retains initial SoC, distinct post-write battery
  reports, trapezoidal sampled positive charging energy, covered seconds and skipped
  over-age gaps. Duplicate, pre-write and future reports cannot add energy. The
  configured energy corresponding to 0.1% SoC provides scale, not proof of actual
  SoC precision or BMS hysteresis. Integration omits the unobserved leading/trailing
  edges and gaps; it is neither a full-window integral nor metered energy.

For independent corroboration, the operator-run
`tools/sigen_raw_diagnostic.py --host HOST --telemetry` reads Backup reserve
**40046**, normal control-register readbacks with function **03**, and plant mode,
grid status/power, SoC, PV/battery power, available battery power limits, capacity
and reported cutoffs with function **04**. Signed powers use +import/-export and
+charge/-discharge. Every register has acquisition start/end timestamps; a failed
read remains explicit without discarding the other readings. Reads are sequential,
**not an atomic snapshot**, and are never invoked by the controller. Optional HA
REST comparisons retain timestamps but explicitly warn about cached unchanged
`last_reported`. Do not substitute read acquisition time for device source time.

Tests: `test_battery_diagnostics.py`, `test_sigen_raw_diagnostic.py`, and the existing
native-policy/control suites use fakes only. No independent live reading is implied.

#### Verified deployment — 13 November 2026

Deployed via ansible-nas, HpeNas inventory, tag `energy_optimizer`, limit
`ansible-nas`, with an invocation-local source-directory override. Recap:
**13 ok, 2 changed, 0 failed, 0 unreachable**. No role, inventory, watchdog or control
threshold was changed for this release.

- Runtime image:
  `sha256:519798c51301c55801e3fbef3dcdd49aae811406f69878ab62a184a46a5f4993`.
  Started **22:43:53.948 UTC / 23:43:53.948 CET**.
- All **42 installed Python files** and **7 frontend assets** match the validated
  source/build. Python manifest SHA-256:
  `1b44e9ca391ba38d7d40c66c1118a744b23efa0632542005c56d949e05ffcb8c`;
  frontend manifest SHA-256:
  `e0f0b1cc3a02f03cbba96860c642ee09fa77f99a8a414b11e27ac164e45e728c`.
  Each manifest hashes a sorted JSON mapping of package-relative file paths to
  SHA-256 content hashes (Python: `.py`; frontend: `web/static/`).
- Shutdown RESTORE `6a0ea0d1-f4d3-48a0-85af-b8b397887af4` verified at
  **22:43:53.508 UTC**; startup RESTORE
  `518630f1-bdf9-4855-95ae-65bcacb33a42` verified at **22:44:08.446 UTC**.
- **22:45:07 UTC**: container and API healthy, `LOCAL_MSC`, lease held,
  watchdog healthy/not stale, MQTT connected, heartbeat age **13.551 s**, no current
  failure or lockout. Mode remains `control`, with battery control, grid charging
  and export enabled. Backup reserve readback verifies **10%**; native cutoff
  remains **0%**. Run `baffaaa1845d4b1fa4e6fb691ad9634b` is `ok/optimal`.
  Public `/healthz` returned HTTP 200.
- Local gate: **1,041 tests passed**, followed by lint, typecheck (**42 source
  files**) and frontend build. The frontend retains the existing two high-severity
  dependency advisories and large-chunk warning. The standalone diagnostic tool's
  lint and mocked read-only protocol/CLI tests also pass.

These observations establish installation and automatic local recovery, not
production exercise of the new failure/ceiling diagnostics. No forced action or
independent live Modbus read was used for deployment verification. The operator-run
tool remains in the source checkout; it is not a new controller polling job.

At a planning/slot-boundary overlap, `continuation_wait` and
`continuation_rejected` retain the boundary, original/latest run IDs, latest status,
start/publication times, planning flag and rejection reason. The existing action
may be physically monitored for at most ten seconds beyond its original expiry;
there is no unbounded waiting or reuse of failed-plan authorization. See
[the transition contract and regression coverage](CONTROL_TRANSITIONS.md).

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
ticks retain their no-write steady-state path. An entry/reversal neutral timeout
uses OFF-first fallback, records the failed command, and enters existing recovery
if fresh local verification cannot complete.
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
Collection, price/meter refresh, EV control, battery control and optimisation
explicitly coalesce with a **two-second dispatch grace** and one instance each.
Older missed work is discarded, not replayed. Submissions delayed by at least one
second retain lightweight `scheduler_dispatch_delay` evidence; normal dispatches
do not add events.

## Provider health and PV cache

Pstryk price/meter health counts failed refreshes (not individual HTTP retries),
preserves last successful coverage on failure, and records the first recovery.
Bootstrap refreshes also contribute to this refresh count. No raw provider payload
or credential is included. Current interval coverage is reported independently of
fetch age; a settlement feed normally ends before the current hour.

Forecast.Solar normalized per-plane points are cached in SQLite, keyed by a hash of
geometry and configured timezone. Successful refreshes schedule the second planning
boundary ahead (normally 30 minutes); transient failures retry at the next quarter
hour instead. Deadlines discard request-start fractional jitter. A 429 respects
`Retry-After` (seconds or HTTP date), with the ordinary refresh interval as its
minimum; replans and process restarts cannot bypass that backoff.

Cache is normal-confidence through **one hour**, and usable with **reduced economic
confidence through six hours** only when every plane and required planning interval
is covered. Requests use Forecast.Solar's `full=1&time=utc` to obtain explicit night
zeros and unambiguous timestamps, rather than filling missing data locally. Older
daylight-only cache may remain non-actionable until its normal refresh; existing
rate-limit deadlines remain in force. Older points are tagged `cached`; the run
records this confidence and an explicit warning while remaining actionable if all
other checks pass. Cache over
six hours, missing planes/coverage and malformed provider responses without valid
cache are not actionable forecasts. Provider health uses the same expiry and exposes
`next_fetch`, `retry_reason`, `cache_max_age_seconds`, age, confidence and coverage.
This relaxation changes forecast economics only: stale telemetry, prices, SoC or
plans, ownership, watchdog and command verification are never waived.

Missing planes or inconsistent plane coverage yield low confidence. Local provider
timestamps use response timezone metadata, falling back to the configured site
timezone; ambiguous/nonexistent offset-free DST hours are rejected. Forecast errors
log sanitized provider identifiers and error codes rather than coordinate URLs.
The existing period-key/hour-start energy mapping is unchanged; its possible
alignment issue is recorded separately in [the reliability follow-up](CONTROL_TRANSITIONS.md).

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
