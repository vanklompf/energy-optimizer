# Next Batch: Unattended Reliability

Status: implemented, deployed through ansible-nas, and verified on 2026-09-06.
Original handoff prepared on 2026-09-05. The problem statements and acceptance
criteria below describe the original batch; current results follow.

## Implementation Results

- Planning attempts now write an incomplete, non-actionable `Run` before preparing
  inputs. Exceptions and cancellation persist a failed outcome and reason. Successful
  run, forecasts, and steps publish atomically in one short transaction. A restart
  cannot reuse an older plan after an interrupted attempt. No schema migration was
  needed; `safety.planning_outcome` distinguishes incomplete, failed, and completed.
- `/api/status` exposes `planning_in_progress` separately. Planning serialization
  includes bootstrap preparation, and cancellation releases the in-memory admission
  state. EV scheduled decisions reject blocked/incomplete attempts; charge-to-100
  and its existing physical interlocks are unchanged.
- Battery and EV control no longer wait behind forecasting/solving. Battery writes
  retain their existing transaction lock; EV relay decisions are serialized. Active
  actions still monitor and restore on expiry while planning is paused or failed.
  Queued admissions recheck the latest run, interval expiry, and age after slow
  authorization. Planning timestamps remain attempt-start timestamps.
- MQTT uses one Paho asynchronous reconnecting network loop with 1-60 second backoff,
  including initial broker failure. Startup is idempotent, disconnected heartbeat
  calls do not enqueue messages, and shutdown/partial initialization stop the loop.
  Connection callbacks never generate controller heartbeats. API transport fields
  distinguish configured, connected, and latest heartbeat acknowledged by the broker;
  broker acknowledgement is not proof of HA acceptance.
- Status serialization computes plant/EV sample age at response time. Watchdog
  observations are timestamped and cached, refreshed through telemetry collection
  and live authorization, and become unknown/stale after expiry. Status HTTP requests
  never fetch watchdog state from HA; authorization still performs live checks.
- Frontend polling waits for each request to settle, aborts after ten seconds and
  on unmount, and ignores late results. Cached sample age keeps increasing during
  refresh failures, including request latency. Existing NowView wording and number
  formatting changes were preserved.

## Verification Results

- `make build-dev` passed.
- Full network-disabled Python suite with read-only `src`, `tests`, and `tools`
  mounts: **428 passed**, including the deployment-discovered EV recovery regression.
- Frontend deterministic polling/API/SSR freshness tests: **4 passed**, using
  `docker run --rm --network none -v "$PWD/frontend:/app/frontend:ro" -w /app/frontend node:20-slim node --test tests/freshness.test.cjs`.
- Existing HA watchdog contract suite in a network-disabled container: **14 passed**.
- Expanded HA watchdog, Sigen overlay, and deployment-contract suite: **32 passed**.
- `make lint`, `make typecheck` (37 source files), and `make fe-build` passed in order
  after correcting new test fixtures and the Paho v2 callback/stub mismatch.
- Tests cover preparation/forecast/solver/publication failures, atomic rollback,
  repeated EV ticks and restart after failure, next-attempt recovery, cancellation,
  independent scheduling, active expiry during paused/failed planning, serialized
  battery cycles, MQTT lifecycle/safety checks, and stale/unobserved API evidence.
- Frontend build still reports **six dependency advisories (two moderate, four high)**
  and a bundle-size warning. Python dependencies emit deprecation warnings. Dependency
  updates remain outside this batch.

## Deployment Findings

The user authorized deployment, live verification, and commits after verification,
then explicitly approved fixing blockers found during deployment.

- The first deployed planning attempt was infeasible. Offline reconstruction from
  stored hourly forecasts reproduced infeasibility with seven optional EV slots,
  but solved optimally without them. Service now retries once after infeasibility
  with only the departure minimum retained. It records a warning, retains all
  physical limits, and does not retry timeouts/errors or repeatedly drop requirements.
- HA's pinned Sigen overlay hid the mode selector whenever Remote EMS was OFF,
  deadlocking OFF-first restoration/readiness. Function-03 read-only diagnostics
  confirmed Remote EMS=0, mode=1 (Standby), and local limits 8.8/9.6 kW, 100/15%.
  Selector availability now requires a recognized mode-register value rather than
  Remote EMS ON. Missing/invalid readback remains unavailable. The targeted
  `homeassistant_overlays` Ansible tag preserves the version check and avoids
  deploying unrelated HA/Zigbee/lighting changes. After restart, HA automatically
  completed its startup guard and cleared the fallback latch on fresh heartbeats.
- A subsequent app replacement encountered the previous process's five-minute
  lease. Docker restart recovery eventually acquired it without manual intervention.
  The deployment role now allows 180 seconds for graceful shutdown and 450 seconds
  for readiness, covering lease expiry, restart backoff, and reconciliation. No lease
  was cleared or bypassed.
- Final live check at 17:37 UTC: container healthy, mode `control`, latest planning
  attempt `ok`/`optimal` (876 ms), fresh telemetry, `LOCAL_MSC`, no active action or
  lockout, watchdog healthy, MQTT connected and latest heartbeat acknowledged.
  Runtime source digest:
  `sha256:ff318bd3a693a7d0d537571f6fe6fab6ba275a8e9b7cc42698a44cf7da0d7f54`.
  The image was built from the uncommitted worktree before commits, as requested;
  its revision label names the pre-commit base, not the later commit history.

## Remaining Boundaries

No second live Compose stack was started. Live checks used status endpoints, HA
readback, and the read-only Modbus diagnostic; no artificial charge/export action
or broker outage was induced. HA tests are configuration-contract tests; MQTT
fault tests use fakes plus Paho's real loop
with network reconnect replaced by a fake. Frontend tests use deterministic hook
timers and server rendering, not browser-driven desktop/mobile verification.
No additional implementation is pending within this expanded batch. Economic reporting,
capability reconciliation, further solver changes, dependency upgrades, and broad
refactoring remain deferred as originally scoped.
The missing `ROADMAP.md` and `sigenergy-control-contract.md` references are
intentionally not restored; no equipment guarantees were inferred from them.

## Next Steps

1. Push the verified commits in `PvOpti`, `ansible-nas`, and `AnsibleNasConfigs`.
   The deployed image source digest includes the verified PvOpti worktree, but its
   baked git revision predates the post-verification commits.
2. Observe ordinary scheduled planning, heartbeat, and watchdog health over the
   next unattended operating period. Do not induce a broker outage or economic
   inverter action solely for verification; those paths are covered by fakes and
   the controller remains fail-closed.
3. Schedule dependency maintenance separately: frontend `npm audit` reports six
   advisories (two moderate and four high), and Vite reports the existing bundle
   size warning. Keep dependency upgrades isolated from control-behavior changes.
4. Take the deferred product work as a separate batch: economic savings reporting,
   capability reconciliation, and solver improvements. Define acceptance tests from
   measured behavior before changing actuation or equipment assumptions.
5. Keep dependency upgrades and broad refactoring separate from that product batch.
6. Keep the unrelated worktrees out of this batch: PvOpti `.opencode/` and
   `docs/solver_improvements.md`; Ansible inventory/vault/input changes and the
   `gabinet_lights` automation; and ansible-nas Zigbee/docs changes.

## Purpose

Reliable, understandable home automation that makes economic battery/PV decisions.
Prefer one process, SQLite, automatic recovery, and clear explanations. Do not add
approval ceremonies, manual re-arming, new services, or distributed infrastructure.

Workspace: `/mnt/nas/media/code/HomeLab`.

Independent repositories:

- `PvOpti`: application, controller, optimiser, dashboard.
- `AnsibleNasConfigs`: site configuration and Home Assistant automations.
- `ansible-nas`: deployment roles.

## Previous Batch

Implemented at the original handoff; it was subsequently committed and deployed:

- Replaced the optimiser's artificial native-dispatch penalty with physical constraints.
- Simplified energy balance and reserve modelling.
- Made HA fallback and startup share an OFF-first retry loop.
- Ensured Python fallback attempts OFF after failed Standby acknowledgment.
- Rejected stale nonzero grid readings during active monitoring.
- Prevented SPA filesystem traversal.
- Added regression tests and updated `docs/DESIGN.md`.

Verification baseline:

- 388 PvOpti tests passed.
- 14 HA watchdog contract tests passed.
- `make lint`, `make typecheck`, and `make fe-build` passed.
- A synthetic 96-interval day solved optimally with production CBC in approximately
  four seconds. This is a regression example, not a production performance guarantee.
- Tests used network-disabled containers; no live equipment was contacted.
- HA tests validate configuration contracts, not live automation execution.
- Frontend build reported six dependency audit advisories and a bundle-size warning;
  dependency upgrades were left outside the batch.

### Worktree Precautions

Recheck status and diffs before editing. Preserve the previous batch and unrelated
user work. Do not assume every dirty file belongs to the next implementation.

Pre-existing user changes at handoff:

- PvOpti: `frontend/src/views/NowView.tsx`, untracked `.opencode/`, and
  `docs/solver_improvements.md`.
- AnsibleNasConfigs: inventory/vault changes, input helpers, and new
  `gabinet_lights` automation/tests.

Read `AGENTS.md` again. It references `docs/ROADMAP.md` and
`docs/sigenergy-control-contract.md`, but those files were absent. Read available
`docs/DESIGN.md` and `docs/self-consumption-default-research.md`; do not invent
missing equipment guarantees. Code locations below are navigation hints and may
shift as changes are applied.

## Scope And Order

1. Persist planning failures and define actionable-plan semantics.
2. Keep active monitoring independent of slow planning.
3. Recover automatically from MQTT startup failure.
4. Make dashboard status promptly available and truthful about freshness.

Defer economic savings reporting, optional-EV infeasibility recovery, capability
reconciliation, solver changes, dependency upgrades, and broad structural
refactoring. No HA automation changes should be necessary unless regression
testing identifies a concrete integration issue.

## 1. Planning Attempts

### Problem

`Service.run_optimise()` persists a run only after forecast preparation and solving.
Earlier exceptions leave the previous successful run looking current. The scheduler
forces EV OFF once, but a later tick can reuse that previous plan.

### Relevant Files

- `src/energy_optimizer/service.py`: `run_optimise()`, `control_ev_charging()`.
- `src/energy_optimizer/scheduler.py`: bootstrap and optimisation error handling.
- `src/energy_optimizer/battery_loop.py`: current-run selection and queued-action validation.
- `src/energy_optimizer/store.py`: `Run`, `PlanStep`.
- `tests/test_service.py`, `tests/test_scheduler.py`, `tests/test_battery_control_loop.py`.

### Intended Behaviour

- Every planning attempt has a durable outcome, including input-preparation failures.
- Failed attempts are distinguishable from no planning attempt yet and ordinary low confidence.
- A completed failed attempt prevents new battery/EV actions from silently falling
  back to an older successful plan.
- An already-active battery action remains monitored against its own expiry, SoC,
  energy and physical-response limits.
- Planning failure while already local does not cause unnecessary inverter writes.
- Explicit EV charge-to-100 override retains its existing semantics and interlocks.

### Implementation Direction

Use existing `Run` storage and status/evidence fields where practical. Keep
successful run-and-step publication atomic. Handle exceptions at one clear
orchestration boundary, including failures before the solver is called. Do not hold
a database transaction open across network requests or solving.

Define planning in progress separately from failure. If a lightweight in-progress
marker is needed, use it only to defer new admission, never active monitoring or
cleanup. Ensure cancellation and restart cannot leave admission permanently blocked.

### Acceptance Tests

- Seed an actionable plan, fail the next planning attempt, then run multiple
  EV/control ticks: the old plan must not reactivate charging.
- API exposes the failed attempt and useful failure reason.
- Failed publication cannot expose partial plan steps.
- The next successful attempt restores normal operation automatically.
- Existing active battery action continues monitoring; queued obsolete actions cannot start.

## 2. Monitoring Independence

### Problem

`scheduler.py` holds `plan_pipeline_lock` and `ev_pipeline_lock` through forecasting,
solving, and post-plan control. Ordinary monitoring waits behind this slow pipeline.

### Relevant Code

- `scheduler.py:96-148`.
- Existing `BatteryMixin._battery_control_lock` in `battery_loop.py`.
- `tests/test_scheduler.py:126-199`, which currently assert that control waits for optimisation.

### Implementation Direction

- Serialize planning against other planning, including bootstrap, without locking
  out control for its duration.
- Retain the existing battery transaction lock rather than introducing another
  overlapping ownership mechanism.
- Serialize EV collection/relay operations only where required; do not hold that
  lock during the solver.
- Preserve the separation between ongoing monitoring and new action admission.
- Remove the quarter-hour sleep heuristic if explicit ordering makes it unnecessary.
- Recheck freshness and current interval after long-running work. Do not refresh
  timestamps merely because a solve finished late.
- Keep heartbeat publication tied to actual controller progress.

### Acceptance Tests

- Pause optimisation with an `asyncio.Event`; demonstrate that battery monitoring
  and EV fault/OFF handling still execute.
- Expired actions restore local operation while planning remains paused.
- Concurrent periodic/post-plan control cannot issue duplicate or overlapping writes.
- Bootstrap and periodic optimisation cannot publish overlapping attempts out of order.
- Cancellation releases locks and in-progress state.
- A genuinely stalled controller still loses heartbeat eligibility.

Use deterministic event-based tests rather than timing-sensitive sleeps.

## 3. MQTT Recovery

### Problem

`start_mqtt()` catches initial connection failure and leaves `_mqtt = None`; broker
recovery does not restore heartbeat publication without restarting PvOpti.

### Relevant Files

- `service.py:289-318`.
- `mqtt_publish.py`: connection and network-loop ownership.
- `web/app.py`: startup/shutdown lifecycle.
- Existing MQTT tests and scheduler tests.

### Implementation Direction

- Prefer the MQTT client's asynchronous/reconnecting capabilities if they cover
  initial failure cleanly.
- Otherwise use a single bounded retry path with backoff.
- Connection attempts must not block the event loop or battery monitoring.
- Prevent duplicate clients/network loops and clean up partial initialization.
- Cancel retries and stop the client on shutdown.
- Distinguish configured, connected and successfully published states.
- Preserve existing heartbeat topics and HA contract.

### Acceptance Tests

- Broker unavailable at startup, then available: heartbeats resume without app restart.
- Repeated failures do not create duplicate clients or rapid retry loops.
- Disabled MQTT never attempts a connection.
- Shutdown during retry leaves no background task or network loop.
- Reconnection does not bypass lease, controller-progress, or recovery checks.

Use fakes; do not connect tests to the home broker.

## 4. Dashboard Freshness

### Problems

- Telemetry serializers expose collection-time `stale` flags without considering
  current row age.
- `/api/status` synchronously calls HA for watchdog evidence.
- Frontend polling uses `setInterval`, allowing overlapping requests and older
  responses to overwrite newer data.

### Relevant Files

- `web/serializers.py`: `_telemetry_dict()`, `_ev_dict()`.
- `web/routes.py`: `_battery_control_status()`, `/status`.
- `battery_loop.py`: `_watchdog_health()`.
- `frontend/src/api.ts`, `frontend/src/hooks.ts`, `frontend/src/views/NowView.tsx`.
- `tests/test_api.py` and existing frontend tooling.

### Implementation Direction

- Compute response-time freshness using existing age policies.
- Preserve timestamps and show sample age/staleness clearly.
- Serve timestamped, cached watchdog evidence from `/status`; HTTP status requests
  should not contact HA.
- Refresh observations through existing controller/collection work where possible.
- Keep display caching separate from actuation authorization: cached healthy status
  must not weaken control checks.
- Poll again after the preceding request completes. Add cancellation and bounded
  request timeout.
- Preserve the user's existing `NowView.tsx` changes and visual design.

### Acceptance Tests

- Originally healthy but old telemetry becomes stale.
- HA unavailable does not delay `/api/status`.
- Unobserved or expired watchdog evidence is reported as unknown/stale.
- Slow responses cannot overlap and overwrite newer state.
- Unmount stops polling and cancels outstanding work.
- Stale data remains visibly stale during refresh failures.

## Verification

Read `AGENTS.md` again and run the gate in order. Start with focused tests during
implementation, then run the complete non-actuating suite.

From `PvOpti`:

```bash
make build-dev

docker run --rm --network none \
  -v "$PWD/src:/app/src:ro" \
  -v "$PWD/tests:/app/tests:ro" \
  -v "$PWD/tools:/app/tools:ro" \
  energy-optimizer:dev pytest -q

make lint
make typecheck
make fe-build
```

From `AnsibleNasConfigs`, confirm the existing HA contract remains intact:

```bash
docker run --rm --network none \
  -v "$PWD:/config:ro" \
  energy-optimizer:dev \
  pytest -q -p no:cacheprovider /config/tests/test_pvopti_watchdog_contract.py
```

Review diffs separately in each repository. Do not deploy, commit, start a live
Compose stack, or contact the inverter without a separate explicit request.

## Completion Criterion

Slow or failed planning cannot stop active monitoring; a failed plan cannot silently
reactivate old scheduled actions; MQTT recovers automatically; and the dashboard
remains responsive and honest during dependency outages.

Update this document with implemented items, verification results, and any remaining
work before handing off another session.
