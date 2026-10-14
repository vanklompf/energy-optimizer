# Control and planning diagnostics

## Recovery verification

`physical_verified` requires power reports newer than the verification request.
Neutral verification requires an in-band battery reading; restored local behaviour
requires three distinct battery source reports, fresh import power, Remote EMS OFF,
and Maximum Self Consumption readback. HTTP polls of the same cached report do not
count as independent samples. HA `last_reported` is preferred to `last_updated` so
unchanged values can still demonstrate a live source.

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
