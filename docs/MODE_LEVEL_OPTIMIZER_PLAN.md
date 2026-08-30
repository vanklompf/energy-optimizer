# Mode-level optimizer implementation plan

Status: implemented and deployed on 2026-08-30 (`cb0e70d`, `a18b3f3`). The mode
optimizer is the acting planner; the explicit-flow optimizer is deleted. The staged
shadow/adapter rollout below was collapsed into a direct cutover with the tested
v1-to-v2 schema migration.

## Goal

Replace the explicit source-to-destination flow MILP with a smaller rolling-horizon
mode optimizer while preserving PvOpti's useful economic behavior:

- grid-import charging during sufficiently cheap intervals;
- deliberate battery export during sufficiently valuable intervals;
- native Sigen Maximum Self Consumption (`LOCAL_MSC`) at all other times;
- battery reserve, hard floor, power, site, and inverter constraints;
- negative-price correctness and no simultaneous import/export or charge/discharge;
- terminal stored-energy value, so a short Pstryk horizon does not cause battery dumping;
- existing EV minimum and opportunistic charging requirements;
- 15-minute replanning from measured SoC;
- the existing battery action lifecycle, Remote EMS transaction, physical verification,
  fallback, lease, and HA watchdog.

The objective is simpler software and operations, not a different safety posture. The
new optimizer should retain at least 97% of the historical economic value of the current
optimizer under a common replay evaluator. This is an acceptance threshold, not a claim
that the current optimizer is economically optimal in production.

## Non-goals

- Do not remove grid charging or battery export.
- Do not change Sigenergy command ordering, verification, fallback, or watchdog behavior.
- Do not change the meaning of the battery operating reserve or BMS hard floor.
- Do not make the controller depend on forecast source attribution.
- Do not add permanent rollout gates, arm tokens, or operator ceremony.
- Do not preserve detailed flow fields indefinitely merely for API compatibility.
- Do not attempt to reproduce Sigen firmware behavior exactly.

## Why this is simpler

The current optimizer decides and persists separate PV, grid, battery, house, and EV
flows. It also encodes native MSC charging and discharging with limiter binaries. PvOpti
does not actuate those flows individually: the controller consumes only deliberate
grid-to-battery and battery-to-grid exceptions, while Sigen owns ordinary local behavior.

The target optimizer chooses one controllable mode per interval:

1. `LOCAL_MSC`
2. `GRID_CHARGE`
3. `EXPORT`

It predicts aggregate battery SoC and grid exchange, but does not claim to know the exact
source and destination of every kWh.

## Target domain model

### Inputs per interval

Introduce a mode-oriented interval input containing only:

- interval start and duration;
- forecast PV and household load energy;
- real buy and sell prices plus price confidence;
- EV availability and requirement flags;
- optional telemetry-derived correction inputs.

Continue using kWh for interval decisions and kW only for power limits. Keep the current
charge and discharge efficiency convention explicit.

### Decisions per interval

The optimizer should expose:

- `mode`: `LOCAL_MSC | GRID_CHARGE | EXPORT`;
- commanded battery power or interval energy for exceptional modes;
- EV on/off and minimum/opportunistic classification;
- predicted ending SoC;
- approximate grid import and export;
- expected interval cost;
- stable reason codes.

It should not expose PV-to-load, PV-to-EV, grid-to-load, battery-to-load, or similarly
attributed flows in its final domain model.

### Approximate native-MSC transition

Create one pure function that predicts the next SoC and aggregate grid exchange from:

- starting SoC;
- forecast net demand (`load + EV - PV`);
- selected mode and exceptional command energy;
- battery efficiency and power limits;
- reserve, hard floor, and upper SoC limit.

For `LOCAL_MSC`:

- forecast surplus charges the battery up to charge power and SoC limits;
- remaining surplus is exported;
- forecast deficit is served from the battery down to the operating reserve;
- remaining deficit is imported.

For `GRID_CHARGE`:

- the commanded grid energy charges the battery subject to available capacity and limits;
- forecast house/EV demand contributes to aggregate site import;
- forecast PV is netted against site demand, but no source attribution is retained.

For `EXPORT`:

- battery discharge serves forecast site deficit first and exports the requested excess;
- discharge remains above the operating reserve;
- aggregate export respects both site and inverter limits.

The transition is an approximation of expected physical behavior. Every live cycle starts
again from measured SoC, limiting accumulated forecast/model error.

## Solver design

Implement a compact mode-level MILP in a new module rather than editing the existing
optimizer in place. Keep the old optimizer temporarily as the reference implementation.

Use, at most, these variable families per interval:

- ending SoC;
- exceptional grid-charge energy;
- exceptional export-discharge energy;
- aggregate import and export energy;
- one binary each for grid-charge and export mode;
- EV minimum/opportunistic binaries when EV is available;
- explicit spill/shortfall variables needed to keep the approximate transition feasible.

Enforce:

- grid-charge and export modes are mutually exclusive;
- no exceptional command below the controller deadband;
- no simultaneous aggregate import and export, including with negative prices;
- battery and site power limits;
- SoC hard floor, operating reserve for economic discharge, and maximum SoC;
- grid charging only on real prices and only when a later real-price opportunity exists;
- export only on real prices;
- EV minimum slot count and opportunistic slot count;
- opportunistic EV charging does not cause aggregate grid import;
- the configured feature flags;
- terminal SoC salvage using the existing pricing rule.

The objective remains:

`import cost - export revenue + degradation + activation margins - terminal energy value`

Add a small, documented penalty for deviation from expected native MSC dispatch when
needed to prevent the mathematical model from exploiting approximation slack. This
penalty must be large enough to reproduce native dispatch preference but must not become
another user-facing tuning surface unless replay demonstrates a real need.

## Implementation stages

### Stage 1: freeze behavior and build a common evaluator

1. Capture the current optimizer's required invariants in focused tests:
   - profitable charge-then-export arbitrage;
   - unprofitable spread rejected after efficiency, degradation, and margins;
   - negative buy and sell prices;
   - no simultaneous import/export or charge/discharge;
   - operating reserve and hard floor;
   - site and inverter limits;
   - short-horizon terminal salvage;
   - PV surplus before and after a grid-charge interval;
   - daylight and night export;
   - EV minimum and opportunistic slots.
2. Add a planner-neutral historical evaluator. It must calculate realized cost from the
   same prices and realized aggregate PV/load series for either planner; do not compare
   the planners' own objective values directly.
3. Define the economic score as avoided cost relative to native `LOCAL_MSC` over the same
   replay period.
4. Store replay fixtures or deterministic synthetic scenarios in tests. Do not make CI
   depend on Pstryk, HA, Forecast.Solar, or the live SQLite database.

### Stage 2: add the mode optimizer

1. Add `mode_optimiser.py` with independent input, parameter, step, and result types.
2. Add the pure native-MSC transition function and test it before adding the solver.
3. Implement the compact model and its infeasible/error result handling.
4. Port terminal salvage rather than creating a second valuation rule.
5. Preserve stable reason codes used by the dashboard and MQTT recommendations.
6. Test exact boundaries: empty/full battery, reserve, zero-duration rejection, zero PV,
   zero load, negative prices, missing real future prices, and partial final intervals.

### Stage 3: integrate without changing live control

1. In the planning pipeline, run the current optimizer as the acting planner and the mode
   optimizer as a shadow planner from the identical snapshot.
2. Record structured comparison data in logs or the existing run snapshot:
   - first-interval mode and power agreement;
   - ending SoC difference;
   - economic score under the common evaluator;
   - solve time and solver status.
3. Do not create shadow battery actions and do not publish shadow recommendations to HA.
4. Avoid adding a permanent database table for comparison data. A temporary nullable
   field in the existing run snapshot or structured logs is sufficient.

### Stage 4: compatibility adapter and controller cutover

Current persistence, API, charts, action classification, and battery intent construction
expect explicit flows. During cutover, add one narrow adapter from a mode step to the
legacy `PlanStepResult` shape:

- `GRID_CHARGE` populates only aggregate grid import and grid-to-battery fields;
- `EXPORT` populates only aggregate battery-to-grid and grid-export fields;
- `LOCAL_MSC` uses the transition's approximate aggregate charge/discharge and grid
  values;
- fields without defensible attribution remain zero rather than inventing sources.

Then:

1. Make the mode optimizer the acting planner.
2. Keep the battery controller contract unchanged for the first deployment: it must see
   the same grid-to-battery or battery-to-grid exceptional energy it sees today.
3. Keep the old optimizer available only in tests/replay during the observation period.
4. Roll back by deploying the previous image, not by adding a permanent runtime selector.

### Stage 5: remove legacy flow contracts

After acceptance:

1. Change battery intent construction to consume `mode` and commanded energy directly.
2. Change action classification and explanations to consume mode steps.
3. Replace API/UI flow attribution with aggregate values:
   - mode;
   - battery charge/discharge power;
   - grid import/export power;
   - predicted SoC;
   - expected interval cost.
4. Update `PlanStep` persistence. Because production SQLite contains existing rows and
   startup uses `create_all()` rather than migrations, choose one explicit strategy:
   - retain old nullable columns but stop exposing them, then remove them only when the
     database is intentionally rebuilt; or
   - add a one-time, tested SQLite migration before deploying the schema change.
5. Remove the compatibility adapter.
6. Delete the old optimizer and tests that assert source attribution or exact MSC limiter
   behavior.
7. Remove PuLP/HiGHS only if the compact optimizer no longer uses them.

### Stage 6: documentation and operational cleanup

Update:

- `DESIGN.md` optimization and storage sections;
- `README.md` feature description;
- API response documentation and dashboard labels;
- solver snapshot schema/version;
- explanations of expected versus physically measured flows;
- `ROADMAP.md` current-state summary after completion.

Do not change `OPERATIONS.md`, the HA watchdog, or the Sigenergy control contract unless
the controller interface itself changes. The optimizer replacement does not weaken their
requirements.

## Acceptance criteria

### Functional

- Grid-charge/export arbitrage works across multiple intervals, not only adjacent prices.
- The first live control intent has the same direction and bounded energy represented by
  the selected mode step.
- The planner never emits both grid charge and export for one interval.
- Negative prices cannot create simultaneous import/export loops.
- Predicted SoC remains within configured bounds.
- Economic export never consumes the operating reserve.
- Plans remain stable at the Pstryk horizon edge.
- Existing live-control and HA-watchdog tests remain unchanged and pass.

### Economic

Evaluate at least:

- 28 consecutive historical days spanning sunny and cloudy weather;
- days with import charging and days with export;
- the shortest and longest normal Pstryk horizons;
- synthetic negative-price and extreme-spread scenarios.

The mode optimizer must:

- retain at least 97% of the current optimizer's avoided cost relative to native MSC;
- not increase battery throughput by more than 5% for the same or lower economic value;
- avoid any single replay day with a materially unbounded loss caused by horizon-edge
  dumping, reserve violation, or import/export cycling;
- produce no more infeasible/error plans than the current optimizer.

If it misses the 97% threshold, first improve the MSC transition or terminal valuation.
Do not restore source attribution unless replay proves attribution itself is necessary.

### Simplicity

Completion requires more than switching planners:

- the old explicit-flow optimizer is deleted;
- source-attribution API and persistence code is removed or intentionally deprecated for
  the existing database lifetime;
- optimizer tests are smaller and scenario-oriented;
- the new optimizer has fewer variable families and binary variables per interval;
- there is one terminal-value rule and one efficiency convention;
- no permanent shadow-planner flag or second production optimizer remains.

## Verification commands

Use the repository's supported non-actuating workflow:

```bash
make build-dev
docker compose -f compose.dev.yml run --rm --no-deps \
  -v "$PWD/tools:/app/tools:ro" app pytest -q
make lint
make typecheck
make fe-build
```

Add a deterministic replay command or test target before Stage 3. It must operate only on
fixtures or an explicit read-only database copy and must never contact the live inverter.

## Expected result

The completed project still performs rolling-horizon import/export arbitrage, but its
planner describes only decisions PvOpti can make and aggregate effects it can reasonably
predict. Forecast and model errors are corrected every 15 minutes from measured SoC,
while the existing independent control and HA safety mechanisms remain intact.
