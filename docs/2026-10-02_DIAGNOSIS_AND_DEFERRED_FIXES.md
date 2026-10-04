# 2026-10-02 diagnosis and deferred fixes

Status: investigation complete. The software slices below were implemented and locally verified on **3 October 2026**, then deployed through ansible-nas to HpeNas on **4 October 2026**. The original diagnosis was read-only; deployment verification is recorded separately below.

Design reviewed against the local checkout on **3 October 2026**. The original incident evidence remains limited to the capture window below; this refinement is source/design review, not a new live-site diagnosis.

## Implementation results (3 October)

| Priority item | Implemented result |
|---|---|
| 1. EV handover | Shared remaining-duration grid; mixed-duration joint EV solver including first-slot-dependent final remainder; actual-duration EV/battery selection; aligned battery action identity; publication coverage/age/plant-freshness checks; separate attempt/model/publication/source times. Hourly forecast values retain full-hour meaning. |
| 2. Verification diagnostics | Distinct neutral source observations with a bounded timeline, rejection/freshness evidence and pending-read timing. Both local timeout paths retain mode/Remote-EMS conditions, channel predicates and distinct-good sample counters. Existing cleanup, recovery and physical acceptance rules are retained. |
| 3. Control contention | Periodic/post-plan routine calls coalesce to one owner plus one pending latest refresh, without a detached task or another actuator lock. Exceptions still invoke fallback; cancellation releases coalescing state. Explicit fallback/shutdown/reconciliation remain separate serialized paths. |
| 4. Status projections | API/UI distinguish historical action failure, current recovery/lockout and latest verified historical recovery; planning authorization is explicitly not evaluated live. Capability evidence provenance/error times and independent provider refresh/cache coverage are exposed. |
| 5. Expected return | Existing patch integrated and verified with partial slots, persisted episode anchors, restart, unknown statuses, reconnection, DST and invalid telemetry. Conditional-return forecasts are labelled in the dashboard. |

Verification: the final gate ran in order: `make test` **798 passed**; `make lint` passed; `make typecheck` passed (**39 source files**); `make fe-build` passed. Frontend deterministic/SSR tests **12 passed**. The first full-suite invocation hit the shell time limit; it was rerun with sufficient time. One existing fake optimal result needed a covering step to satisfy the new publication contract. Python emitted the existing HTTP-client deprecation warnings; the frontend build emitted its bundle-size warning and reported zero dependency vulnerabilities.

Remaining evidence-dependent work: compare naturally occurring settling traces before changing neutral thresholds/timeouts; measure remaining long-transition overlap before considering a nonblocking transition refactor; observe ordinary active-charging replans and later battery boundaries. The deployment checks below do not establish those longer-term outcomes. The acceptance lists retain the design's broader evidence/replay criteria; passing software regressions is not an exact replay of the October incident captures.

### Deployment verification (4 October)

- Applied `nas.yml` through ansible-nas with HpeNas inventory, `--tags energy_optimizer --limit ansible-nas`. Recap: **14 ok, 2 changed, 0 failed, 0 unreachable**. The local runtime image was rebuilt from the worktree; no Git commit was created.
- Container started at **10:18:33 UTC / 12:18:33 CEST**, image `sha256:fc3dc0b7dd163e31b69820f11c483d780adfc1b3efb43d4e2e29912e086c617c`. Both old-process shutdown and new-process startup persisted verified local restoration; startup local verification recorded three qualifying samples at **10:18:48 UTC**.
- Compared installed runtime-package contents with the verified worktree: **39 Python files**, SHA-256 `6f615c5fa82ed19a628a663fdf21df3301f42d0e17f4fdc8f370a4e32bbd9bfa`; **7 frontend assets**, SHA-256 `4f42778289c0353d3fec92541975f1fb6c2088dd3a3e6b7c943389c8f4a48ee3`. Both manifests matched exactly.
- Bootstrap run `22ce24e9006f46cc813e466941311039`: **ok/optimal**, solver **1489.869 ms**. Its first step starts at **10:19:01.996894 UTC** with `dt_hours=0.18277864055555557`, ends at **10:30 UTC**, and is followed by a full aligned interval. This confirms deployed off-boundary coverage; EV was intentionally deferred, so it is not an active-charging continuity replay.
- At **10:21:36 UTC / 12:21:36 CEST**: container **healthy**, zero restarts; mode **control**; controller **LOCAL_MSC**; lease held; fresh telemetry; watchdog healthy/fresh; MQTT connected and heartbeat acknowledged (2.72 seconds old); no lockout or current failure. Provider refreshes succeeded, with 36 contiguous cached price hours against an 8-hour planning minimum. No new exceptional operational events were returned for the deployment window.
- Local `/healthz`, local dashboard and `https://pv.korta.top/` returned HTTP 200. Existing live direction flags, site limits and charge strategy matched inventory before deployment and remained enabled. Verification used read-only status/event/log inspection; no artificial EV/battery action was induced.

## Scope and evidence

Read-only review of 2 October 2026, **00:00–19:54 Europe/Warsaw (CEST)**. This is not a complete 24-hour report. Sources: live status and plan, both UTC-date run lists covering the local day, paginated diagnostic/control events, container logs, and source inspection. Source comparison used checkout HEAD `0c3cb62`; the deployed image revision was not independently hashed.

- 99 planning runs: all `ok` and optimal; all 112 solver stages optimal. Solve times 0.138–5.102 seconds against a 60-second budget.
- 710 unique control events covered the local-day window. Eleven battery actions: nine completed, one cancelled, one active; all EXPORT.
- At capture: export physically active, watchdog healthy, lease held, MQTT connected, no lockout.
- No code/configuration changes, deployment, restart, or actuator commands during diagnosis.

The **30-minute expected EV return** patch was present as uncommitted, undeployed work at diagnosis and has now been integrated with the handover changes. It addresses demand forecasting while unplugged, not the plan-handover gap below.

### Recent issue and implementation check (3 October)

- `gh issue list --state all --limit 30` returned no issues for the configured remote, [`vanklompf/energy-optimizer`](https://github.com/vanklompf/energy-optimizer). Repository metadata reports issues enabled and zero open issues. There are no GitHub issue numbers to attach to this backlog; the operational incidents below are its evidence.
- Local HEAD remains `0c3cb62`. Recent reliability commits already added durable provider/scheduler/solver diagnostics (`5eb8f95`) and fresh physical recovery evidence (`5e06873`). Extend those mechanisms rather than creating another incident store or verification framework.
- [`NEXT_BATCH_RELIABILITY_PLAN.md`](NEXT_BATCH_RELIABILITY_PLAN.md) records atomic publication, durable failed attempts and control independence as implemented. The remaining EV problem is **successful publication without current coverage**, not missing failure persistence or a solver-wide control lock.
- `ModeIntervalInput`, `ModeStepResult` and `PlanStep` already carry `dt_hours`. However, EV selection in `service.py` and battery selection through `safety.select_current_interval` still assume `settings.step_minutes`. Supporting a partial first interval therefore needs an end-to-end duration audit, not just a rounding-helper edit.
- The worktree contains the expected-return patch in configuration, planning, service, README and its new regression tests. The diagnosis document itself is untracked at review time. Keep these existing changes intact.
- `AGENTS.md` references `docs/ROADMAP.md` and `docs/sigenergy-control-contract.md`, but both are absent in this checkout, as already recorded in the reliability plan. Use available `DESIGN.md`, current code and existing emulator tests; no additional inverter behavior is inferred from missing documents.

## P1 — EV charging loses current-slot coverage after replanning

### Observed

Charger OFF at **09:23:03, 09:53:03, 10:23:03, 10:53:03, 11:23:03**, reason `current optimiser plan unavailable`, immediately after successful off-boundary replans. Charging resumed at approximately 09:30, 10:00, 10:30, 11:00 and 11:30. The later OFF at 11:45 was ordinary planned deferral, not this defect.

### Cause and confidence

`planning.py::_next_interval_start` rounds a time more than 60 seconds into a slot to the next slot. `_build_intervals` omits the current interval. `service.py` EV control selects the latest attempt and requires a step covering now; while a replacement is actively computing it may use the immediately preceding run, but a successful or failed completed replacement becomes authoritative. `ev_control.py` switches OFF when that instruction is absent.

Reproduced helper behavior: **09:22:56 → first replacement interval 09:30**. Thus a successful replacement plan can remove current-time coverage. Logs, source, and the rounding reproduction support this diagnosis; individual historical PlanSteps were not replayed. This predates the Pstryk outage and is not a solver failure.

### Proposed fix

**Choose a remaining-duration first interval in the joint model.** It lets the replacement explicitly decide ON or OFF now and account for EV, household, PV and stationary-battery energy together. A relay-only carry-forward would leave unmodelled load before the new horizon; modelling its bridge correctly would require much of the same accounting while obscuring immediate replacement decisions.

Implementation contract:

1. Retain `Run.ts` as the attempt-start timestamp. Capture a separate `model_start_at` after preparation, when selecting the measured initial state; record plant/EV source timestamps and publication time in existing run JSON diagnostics. Do not relabel old measurements as fresh.
2. Build one canonical interval grid shared by forecasting and `_build_intervals`: first interval `[model_start_at, next aligned boundary)`, then normal aligned intervals. At an exact boundary the first interval is full length. Remove the 60-second full-slot grace from this path. Keep UTC instants internally; local time determines readiness policy only.
3. Use the actual first start as `PlanStep.interval_start` and its remaining hours as `dt_hours`. Obtain first-slot PV/load energy from the corresponding aligned forecast slot, scaled by remaining/full duration (an explicit constant-average-power approximation). Never look up an off-grid timestamp and silently substitute zero. Apply the same duration to energy limits, efficiency losses, costs, terminal state and EV candidate capacity. Hourly forecast persistence must keep its existing meaning; do not interpret a partial-hour sum as a full-hour forecast.
4. Replace fixed-duration coverage checks with `start <= now < start + dt_hours` for both EV and battery. Audit readiness/shortfall slot-count diagnostics, candidate selection, dwell constraints, forecast aggregation, replay, notification ranges and frontend chart widths. The joint model already accepts AC-energy targets; duration-based feasibility and reported shortfall must agree with those targets.
5. Preserve the battery ledger's **one action per aligned slot** identity. Derive its canonical slot start separately from the partial model start; keep the original boundary as expiry. Repeated off-boundary replans must not create a fresh battery action identity or restart a terminal action within the same slot. Active battery actions retain their existing lifecycle, integration and target ownership; partial plan accounting is not delivered-energy accounting.
6. Publish the successful run and its steps atomically as today. Just before publication, check that the replacement covers publication time and remains eligible under existing freshness/age rules. If a slow solve crossed a boundary, a later step may supply coverage; never publish an already-ended first step as a current instruction. A result with no covering step is non-actionable with an explicit coverage reason and recovers through normal replanning, rather than an unbounded solve-retry loop. Record model-to-publication delay; energy forecasts remain model-time predictions, not a claim that elapsed charge was delivered.
7. Keep the existing, time-limited preceding-run behavior **only while a replacement is actively computing**. A completed blocked/failed attempt, cancellation or interrupted startup must not search older runs for ON. A covering replacement OFF is authoritative and follows existing minimum-on dwell; fault/forced-OFF behavior still bypasses dwell.

For example, **09:22:56 → 09:30:00 is 424 seconds = 0.117777… h**, not 0.25 h. At charger power `P`, that interval permits at most `P × 424 / 3600` kWh AC; EV stored energy applies charging efficiency once. Initial SoC comes from measured state, not the previous plan's predicted boundary SoC. Further replans rebuild the remaining horizon from measured state, never add previous planned energy as delivered energy.

Keep existing live checks and failed-pipeline behavior. The operator accepts energising an unplugged charger; this handover change adds no new availability restriction and does not alter the existing unplugged-OFF predicate. The expected-return forecast remains conditional future demand, not live relay authorization.

### Acceptance tests

- [ ] Real service regression: charge active, successful replan at 09:22:56; no OFF caused solely by missing current-slot coverage.
- [ ] Exact interval boundary, first-minute grace boundary, and remaining-duration energy accounting.
- [ ] At 09:22:56, assert the first duration is 424 seconds and scaled PV/load/EV/battery energies obey the same site balance; at +60 and +60.001 seconds there is no discontinuous full-slot accounting.
- [ ] Delayed preparation uses a separate model timestamp; delayed publication crossing a boundary selects a genuinely covering step or records a non-actionable coverage outcome. Persist/reload the partial steps and verify both controllers' end-exclusive selection.
- [ ] A replacement that intentionally stops charging takes effect correctly.
- [ ] Failed/blocked replacement, startup failure, expired instruction, and target reached preserve existing behavior; no stale-plan ON after pipeline failure.
- [ ] Repeated SoC-triggered replans do not repeatedly interrupt charging or double-count delivered energy.
- [ ] Connected and expected-return EV forecasts remain consistent with the joint home-battery balance.
- [ ] Repeated partial-slot plans retain one aligned battery action identity, cannot restart a terminal same-slot action, and preserve active-action energy integration. Partial capacity affects readiness/shortfall reporting and API/chart duration consistently.

## P1 — Battery neutral verification repeatedly times out

### Observed

At the **19:00, 19:15, 19:30 and 19:45** export boundaries, Standby was acknowledged but the neutral check exceeded its 30-second deadline. Last fresh battery readings were respectively **+0.142, +0.152, +0.126 and +0.135 kW**, outside the configured **±0.120 kW** band. Samples were roughly 3–4 seconds old.

Cleanup restored local settings and acknowledged Remote EMS OFF. Local behavior was subsequently verified at **19:00:54, 19:15:57, 19:31:06 and 19:46:41**. All four affected export actions ultimately completed. Successful morning comparisons reached the neutral band after roughly 24–25 seconds, including samples +0.057, +0.079 and +0.101 kW.

Source at diagnosis: `sigenergy_control.py::_wait_neutral`, `_poll_neutral`, `_fresh_power`, and restore cleanup. The implementation now shares freshness evaluation through `_power_predicate`.

### Interpretation

Confirmed: the neutral predicate was not satisfied before its deadline. Not established: why the residual stayed outside the band, whether it would have settled with more time, or whether HA reporting explains the difference. This is not evidence that full-power export continued or Standby was ignored.

### Proposed investigation and fix

- Capture the complete timestamped settling sequence and independent read-only inverter evidence where available, distinguishing command acknowledgment, observation delay and physical residual power.
- Compare successful and unsuccessful transitions under comparable site conditions.
- Change the neutral predicate or timeout only if measured behavior justifies the change. Do not widen the band or extend deadlines merely to hide warnings.
- Keep local restoration independent of a failed neutral check, with verified recovery recorded separately from the initial failure.

### Concrete diagnostic slice

Extend the existing `attempt_id`/sequence-tagged `BatteryCommandEvent` timeline. Record each **distinct source report** during the bounded settling phase, not each 0.2-second poll: battery value, source timestamp/age, elapsed monotonic time, requested-at timestamp, configured band/deadline, and rejection reason. Keep a bounded in-memory summary for timeout even if persistence fails. Track read-start/read-complete timing in memory and include it with distinct observations or timeout, together with the pending read on outer deadline expiry; do not persist two events per poll. This distinguishes observation latency from fresh out-of-band residuals.

Neutral verification currently requires one finite, fresh, post-request battery report within the band; it does not require three reports. Local recovery has a different predicate and requires three distinct qualifying battery reports. Preserve that distinction in diagnostics and tests. Command acknowledgment, neutral verification, configuration readback, Remote EMS OFF and local-behavior verification are separate facts.

On neutral timeout, the current `_fallback` attempts local-limit writes and OFF, returns `fallback_neutral_timeout`, then relies on automatic recovery for physical local verification. Preserve this recovery path and emergency OFF on exceptions. Do not make cleanup wait for a new evidence collector. Compare ordinary transition traces with read-only `tools/sigen_raw_diagnostic.py` evidence where retained/available; HA and raw inverter observations need their own timestamps and units. Select any threshold change only after the traces distinguish reporting delay from residual physical power.

### Acceptance tests

- [ ] Replay recorded residual values just inside/outside the configured band, fresh versus stale samples, and deadline expiry.
- [ ] Acknowledged Standby without qualifying physical evidence is not reported as verified neutral.
- [ ] Timeout still executes the full local-restoration sequence and records its outcome.
- [ ] Recovery success does not erase the failed attempt's history or display it as an ongoing fault.
- [ ] Any future physical characterization/configuration change is separately scoped; this document authorizes no live changes.
- [ ] Repeated identical HA reports produce one settling observation, new reports preserve the sequence, and a hanging read leaves a timeout with last-completed evidence plus the pending phase. Diagnostic-sink failure cannot delay OFF.

## P2 — Local-recovery timeout lacks decisive diagnostics

At **19:46:11**, the first local-behavior retry also timed out. Last saved sample: battery **−0.289 kW**, grid import **0**, with configuration readback correct. A subsequent attempt verified local operation at **19:46:41**; the next export was verified at **19:47:09**.

The local predicate requires Remote EMS OFF, MSC mode, fresh post-request battery and grid timestamps, and three distinct qualifying battery samples. The saved timeout does not preserve the failing condition, mode history or sample counter. The precise cause of this additional timeout therefore remains unknown.

Proposed fix: persist a compact predicate diagnostic on timeout: mode/ownership values, each freshness result, source timestamps, distinct sample count, required count, and last rejection reason. Avoid logging credentials or high-frequency successful polling. Test each rejected condition independently with fakes.

Use one predicate evaluation result to drive both the boolean decision and its diagnostics, avoiding a second implementation of the acceptance rules. Include `remote_ems`, local work mode, `requested_at`, battery/grid source times and ages, finite/post-request/fresh results for each channel, `charging`, `importing`, consecutive distinct-good count, required count (three), last counted source time, rejection reasons and current read phase. Configuration readback is separately attributed to its own time/attempt; Remote EMS OFF alone is not verified local operation.

Update this snapshot **before every read and early continue**, including Remote EMS ON/missing. Both monotonic-loop expiry and the outer `asyncio.timeout` must emit the same diagnostic shape. The outer-timeout branch currently loses the local counter, and the Remote-EMS rejection branch may retain only an empty or older power sample. Unknown/unread values must be explicit, not copied from a previous attempt. Stable consecutive distinct samples remain the rule: duplicate source timestamps do not advance the count, and a rejected sample resets the streak.

Acceptance extends `tests/test_control_diagnostics.py` and `tests/test_sigenergy_control.py`: isolate remote ON/missing, wrong/missing MSC mode, missing/nonfinite/future/stale/pre-request channel evidence, charge-with-import contradiction, duplicate timestamps and streak reset. Exercise both timeout mechanisms, a read hanging at each phase, recovery on the next attempt, and a failing diagnostic sink. These are fake/emulator tests, not live transitions.

## P2 — Transition work exceeds the control cadence

Seven `battery_control` overlap skips occurred at approximately **07:15:56, 07:30:56, 07:45:56, 18:45:56, 19:15:56, 19:30:56 and 19:45:56**. Previous invocations lasted 31.3–45.1 seconds; recorded lock waits were roughly 15–27 seconds. All had subsequent scheduler completion records.

These are missed polling invocations, not seven lost export actions. Scheduler completion alone does not prove physical restoration. Contention also occurs during successful transitions, so correcting only the evening neutral check will not necessarily eliminate it.

Proposed fix: first remove queued duplicate **routine** cycles, then decide from phase evidence whether a transition refactor is needed. Planning itself already runs outside the battery lock. `scheduler.py::_plan` still awaits post-plan battery control, while the periodic battery job enters the same `control_battery` lock; APScheduler's per-job `max_instances=1` does not serialize these different callers.

Give periodic and post-plan routine requests one coalescing admission path to the existing owner: when a cycle is in flight, retain at most one pending refresh, return an explicit deferred result, and re-read current plan/time/state when it runs. Do not merely discard every busy request and lose a replacement-plan wakeup. Forced fallback, shutdown, lease loss and recovery retain priority and must not be dropped as routine duplicates. A drain task, if used, needs explicit exception handling and shutdown ownership; no fire-and-forget actuator tasks.

Keep complete command transactions serialized initially. Record caller, request/start/end, deferred requests, lock wait and transition phase durations using existing activity/diagnostic storage. This small slice can remove waiting periodic jobs without rewriting physical verification. Remaining overlap skips inside genuinely long transitions are acceptable evidence, not something to hide by lowering cadence or warnings.

If traces still justify nonblocking transition advancement, scope it as a subsequent slice: one owner with persisted action lifecycle plus attempt-local deadline/counter, no transaction lock across passive waits, but serialized commands and observations belonging to the same attempt. Restart with an in-flight transition enters existing reconciliation/recovery instead of replaying an uncertain ON. Freshness, expiry and headroom are rechecked immediately before admission/writes. Preserve heartbeat's existing lease/progress eligibility: ordinary bounded settling may be responsive, but a hung owner must not keep itself healthy using timer activity alone.

Acceptance: fake slow transitions spanning multiple ticks produce no duplicate actuator commands, keep telemetry/heartbeat responsive, and publish accurate transition/recovery state.

Also test simultaneous periodic/post-plan requests, a replacement arriving while busy, forced fallback during entry, cancellation/shutdown, lease loss and restart reconciliation. Coalescing must be bounded, the latest pending request must be serviced, and a stalled owner must still expire heartbeat eligibility. Extend `tests/test_scheduler.py`, `tests/test_battery_control_loop.py` and `tests/test_observability.py`; scheduler completion is never substituted for physical recovery evidence.

## P3 — Provider outage and misleading status presentation

### Pstryk outage: recovered, no urgent planner change

Prices and settlement-meter refreshes failed with HTTP 503 at **10:39:56 and 10:54:56**, recovering **11:09:57–58**. Four refreshes failed across twelve transport attempts. Cached coverage kept the 10:45 and 11:00 plans actionable. No Forecast.Solar failure today was found.

Retain bounded retries and cached-data behavior. Add/retain regression coverage distinguishing provider failure from usable cached price coverage. Never fabricate settlement data or replace missing billed intervals with inverter counters. Consider clearer UI outage/recovery timestamps rather than more aggressive retries.

Expose prices and settlement refresh as independent provider operations using the existing durable provider events: last attempt, last success, current attempt outcome and outage/recovery times. Display cache coverage for the **requested planning horizon** separately from provider availability. A 503 with sufficient cached prices may leave planning actionable; a subsequent transport success does not prove all requested settlement intervals exist. Never let a price-refresh recovery clear a meter-refresh failure. Extend provider diagnostic and API tests for these cases.

### Retained errors are not current failures

- Capability snapshots retain `HaError: HA get_states failed` from cached/startup discovery. There is no evidence of 99 HA outages.
- Planner snapshots show `lease_not_held` / `watchdog_unhealthy`, while live authorization has a held lease and healthy watchdog. Planning and live authorization contexts differ.
- Completed actions may retain `failure_reason` from a recovered attempt because null transition values do not clear historical fields.

Proposed fix: distinguish **historical event**, **planning-only/not evaluated**, and **current live condition** in API/UI projections. Preserve incident history while showing the latest verified recovery. Test recovered actions, cached capability errors and planning-only authorization separately.

### Projection contract

- Derive current controller condition from current controller/recovery/lockout state and age-qualified live observations, not the last non-null action error. Keep raw `failure_reason` for compatibility/history; add an explicitly scoped current failure and latest verified recovery reference/time. A later verified recovery resolves the current incident without deleting the failed attempt. A newer unresolved recovery failure takes precedence over an older success.
- Mark planner authorization as `planning_only`/`not_evaluated` for lease/watchdog checks that were not performed in that context. Preserve real planning blockers and original snapshots. Do not make a planner warning look like a live lease failure or make not-evaluated look healthy.
- For capabilities, show accepted-cache provenance and last discovery error/time separately from current drift/validity. Cached startup HA errors do not establish a present HA outage; unknown or expired evidence remains unknown/stale.
- Prefer additive fields in `web/routes.py`/`web/serializers.py` and existing JSON/events before any schema change. Latest evidence must be ordered by occurrence and associated with its action/attempt, not merely by the newest row update. `last_verified_action` is historical evidence, not proof of a currently healthy inverter.
- API and frontend tests cover recovered completed actions, a newer failed recovery, an older success with stale evidence, cached capabilities and planning-only checks. Status projection performs no HA/network requests and does not change actuation authorization.

## Expected-return patch and EV forecast context

Nine unavailable EV commitment runs occurred **18:03:56–19:01:56**, while absent-car demand remained unscheduled in the deployed behavior. At **19:03:56**, reconnection restored a feasible commitment. At capture, SoC was 29%, with 2.7 kWh AC planned and a forecast 50% crossing at **08:54:46 on 3 October**. These are forecasts, not delivered charge.

The originally pending 30-minute expected-return patch addresses this absent-car planning limitation and is now integrated. It must not be confused with, or credited as fixing, the morning current-slot handover bug.

When reviewing that patch, retain its clock anchored to the first observed unplugged sample since the last known connection, rather than restarting the 30-minute delay at each replan. Reconnection replaces the assumption with observed availability. The partial-slot grid must test availability against the actual interval start; expected return within a slot must not enable charging before that instant. Deferring to the next aligned slot is an acceptable conservative forecast for this batch. Test expected return already in the past, unknown status between unplugged observations, restart/retained history, readiness boundaries and the distinction between conditional planned energy and measured delivery.

## Impact limits

The nine completed actions recorded **13.50311 kWh delivered against 13.56891 kWh target**. These are controller-integrated battery quantities, not billed export. Targets are reduced to remaining runtime after activation, so their small difference excludes startup delays. Do not use it to claim negligible lost opportunity or calculate fault-attributable financial loss. A financial assessment needs original historical plans, actual telemetry and settled Pstryk export/import intervals.

PV calibration changed from 1.027 to 0.599 over a rolling sample of twelve clean completed daylight hours. This is not today's generation total or evidence of a provider outage; no calibration change is proposed from this fact alone.

## Suggested implementation order

1. Reproduce and fix the EV current-slot handover gap with service-level tests and the full duration/ledger audit above. Outcome: successful replans supply a covering ON/OFF instruction with a consistent joint energy balance.
2. Add decisive neutral/local verification diagnostics using the existing event ledger. Outcome: every failed predicate/read deadline is explainable; existing cleanup/recovery behavior passes unchanged. Compare retained ordinary settling traces before proposing a threshold change.
3. Coalesce routine transition requests without parallel actuator writes. Outcome: bounded pending work, preserved priority recovery and no duplicate admission. Only then consider a separate nonblocking-transition refactor from measured residual contention.
4. Clarify historical versus current status and per-operation provider/cache state in API/UI. Outcome: recovered incidents remain visible in history but do not masquerade as active failures.
5. Include the integrated expected-return behavior in any requested deployment's ordinary-operation verification.

For each code change, keep changes narrow and preserve existing uncommitted work. This note is a backlog, not deployment authorization.

Follow the repository gate in order for implementation: targeted tests, `make test`, `make lint`, `make typecheck`, `make fe-build`. Use Docker/Compose and existing HA fakes/emulator. The implementation gate results are recorded above. After any requested deployment, compare naturally occurring off-boundary replans and transition attempts using attributable run/action/attempt IDs; do not report an incident fixed solely because the scheduler completed or an acknowledgment succeeded.

## Evidence locations and retention

The essential findings and numeric evidence are recorded above so this note stands alone. Detailed raw captures currently reside outside the repository in temporary scratch storage and may be pruned:

- `/home/terion/.hermes/cache/scratch/pvopti-battery-20261002/`: coverage summary, today's actions/events, restore timelines, captured status.
- `/home/terion/.hermes/cache/scratch/pvopti-20261002-provider/`: detailed findings, both UTC-date run lists, diagnostics pages, reduced runs, rounding reproduction and source snapshots.
- `/home/terion/.hermes/cache/terminal-output/out-1790963685-1594-e190.log`: full captured container log.

Re-fetch or explicitly preserve sanitized raw evidence before an exact historical replay; do not assume these temporary paths remain available.
