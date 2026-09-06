# Deferred product work design

## Goal

Deliver the three product features deferred after the reliability batch:

1. explain realized electricity cost and estimated savings;
2. finish capability reconciliation so planning, control, and status agree;
3. improve exceptional battery decisions using measured value and physical effect.

The sequence is intentionally evidence-first. Reporting and read-only diagnostics land
before any change to live actuation. Existing unattended `EO_MODE=control` operation,
automatic recovery, the single-owner lease, physical verification, and the independent
HA OFF-only watchdog remain the operating model.

This document describes the next product batch. Dependency upgrades, broad refactoring,
and cleanup that does not enable one of these outcomes remain separate work.

## Current baseline

The reliability batch already provides the foundations this work must preserve:

- every planning attempt is durable and the newest attempt is authoritative;
- only a PuLP problem-optimal and solution-optimal result is actionable;
- solver termination, incumbent, bound, gap, limit, version, and duration are exposed;
- optional EV charging has one bounded infeasibility retry;
- exceptional actions have durable lifecycle and physical command evidence;
- settled Pstryk import/export and actual telemetry are retained indefinitely;
- a pure replay compares a decision sequence with native `LOCAL_MSC` over identical
  realized inputs;
- capability discovery, conservative resolution, accepted-snapshot persistence, drift
  blocking, and basic dashboard status already exist;
- fixed exceptional-mode activation cost and a minimum planned meter effect already
  suppress some marginal solver choices.

The remaining gaps are narrower:

- replay is test-only and its simulated `realized_cost_pln` is not billing truth;
- there is no persisted report, API, or dashboard view for actual cost or savings;
- operational plans expire after 30 days, so they cannot be the permanent reporting
  ledger;
- capability discovery runs at startup but is not periodically reconciled;
- current drift state is recalculated on each discovery, so an unavailable read after a
  valid mismatch can incorrectly clear the blocker;
- the effective export limit and native transition do not consistently apply the
  inverter AC limit in both directions;
- capability status contains full backend evidence, but the typed frontend contract and
  UI expose only part of it;
- planner modes are filtered using absolute planned import/export, not incremental meter
  effect relative to native MSC;
- `expected_financial_value_pln` is not populated into live intents, and pre-entry
  headroom can still become non-actionable only after Remote EMS ownership begins;
- solver inputs are not retained as an immutable reproducible case.

## Product and safety rules

1. **Label facts and estimates separately.** Settled meter cost is actual. Native-MSC
   counterfactual cost, battery degradation, terminal energy value, and avoided cost are
   estimates and must be named as such.
2. **Use one complete evidence window.** A report interval is eligible only when settled
   meter energy, the applicable tariff, required telemetry aggregates, and the applicable
   site configuration are all present. Do not zero-fill or substitute inverter counters
   for Pstryk billing data.
3. **Do not claim source attribution.** Aggregate meter, PV, load, battery, and EV energy
   are sufficient. Do not invent PV-to-battery or battery-to-grid flows.
4. **Keep the baseline stable.** The first report baseline is native Sigen maximum
   self-consumption with the observed EV load held fixed. This measures battery-control
   value, not value from EV scheduling. Add an EV counterfactual only as a separately
   specified metric.
5. **Negative value remains visible.** A period in which control cost more than the
   baseline reports negative estimated savings; it is never clamped to zero.
6. **Discovery does not grant permission.** Equipment ratings remain upper bounds. Site
   wiring, import/export contracts, restore values, policy, and direction gates remain
   explicit configuration.
7. **No actuation from unmeasured thresholds.** New meter-effect or financial-benefit
   gates run as diagnostics until ordinary production evidence supports their values.
8. **No new service or approval flow.** Use the existing process, scheduler, SQLite,
   REST API, and dashboard. Drift and transient faults recover automatically where the
   accepted capability identity matches again.

## Economic reporting

### Metric contract

For each complete settled interval, compute the actual meter cash flow:

```text
actual_meter_cost_pln = import_kwh * effective_buy_price
                      - export_kwh * effective_sell_price
```

The actual cash-flow prices are Pstryk's applicable billed buy and sell tariff fields.
The optimiser's configured import adjustment and activation penalties are policy terms,
not billed charges, and must not be included. The report must expose this subtotal
separately from estimated battery degradation so it can be reconciled directly against
Pstryk data.

Evaluate a native-MSC counterfactual over the same realized PV, reconstructed total
behind-meter demand, interval duration, prices, starting SoC, and versioned
physical/economic configuration. Use the existing settlement-boundary balance, in
AC-equivalent interval energy:

```text
total_demand_kwh = pv_kwh + settled_import_kwh + battery_discharge_ac_kwh
                 - settled_export_kwh - battery_charge_ac_kwh
```

Reject a materially negative result rather than clamping contradictory evidence. Total
demand already includes observed EV charging; the reporting evaluator must not add EV
energy a second time. Holding total realized demand unchanged measures battery-control
value while treating all household and EV consumption as fixed.

The transition model represents battery charge/discharge on the stored-energy side. For
the estimated actual degradation component, normalize integrated AC-equivalent telemetry
to the same basis:

```text
measured_charge_soc_kwh = battery_charge_ac_kwh * eta_charge
measured_discharge_soc_kwh = battery_discharge_ac_kwh / eta_discharge
measured_throughput_kwh = measured_charge_soc_kwh + measured_discharge_soc_kwh
```

Record this energy-basis convention in the calculation version. A hand-calculated
fixture must prove the demand balance, efficiency conversion, and one native transition.
Apply the same terminal stored-energy valuation to actual and counterfactual boundary SoC
so a report boundary cannot manufacture savings by emptying the battery.

Any positive `spill_kwh` from the native transition means the realized demand and
configured historical limits cannot be represented by that counterfactual. Exclude the
segment with `native_transition_spill` rather than capping away demand or revenue.

The top-level values are:

```text
actual_meter_cost_pln
actual_estimated_degradation_pln
actual_economic_cost_pln
native_estimated_economic_cost_pln
estimated_savings_pln = native_estimated_economic_cost_pln
                      - actual_economic_cost_pln
```

The component equations are:

```text
actual_economic_cost_pln = actual_meter_cost_pln
                         + measured_throughput_kwh * degradation_cost_pln_per_kwh
                         + actual_starting_soc_kwh * terminal_value_pln_per_kwh
                         - actual_ending_soc_kwh * terminal_value_pln_per_kwh

native_estimated_economic_cost_pln = native_meter_cost_pln
                                   + native_throughput_kwh
                                     * degradation_cost_pln_per_kwh
                                   + native_starting_soc_kwh
                                     * terminal_value_pln_per_kwh
                                   - native_ending_soc_kwh
                                     * terminal_value_pln_per_kwh
```

Both paths start from the same measured SoC. Split a day at every site-configuration or
effective-capability change and apply each segment's own starting/ending inventory value
and terminal-value policy; daily values are the sum of complete segments. Never apply one
terminal value across a configuration boundary. Because settled and telemetry evidence is
hourly, exclude an interval straddled by a configuration change with
`configuration_changed_within_interval`; do not split its aggregate energy. Segment
boundaries are the remaining complete interval boundaries. Optimiser activation penalties
and margins are excluded from both economic-cost equations because they are decision
policy, not cash flow or estimated battery wear. Their effect remains visible indirectly
in which actions the optimiser selected.

Also expose settled import/export, estimated battery throughput, starting/ending SoC,
terminal value, covered interval count, excluded interval count, and completeness. The
UI must call the result "estimated savings" and identify `LOCAL_MSC` as the baseline.

### Data and persistence

Refactor the pure replay evaluator only as needed to accept actual settled meter cost
separately from its counterfactual transition. Keep counterfactual simulation in one pure
domain function so unit tests and production reporting use the same equations.

Add a permanent aggregate report ledger independent of `runs` and `plan_steps`. One row
per local calendar day is sufficient for the first release. Store:

- local date, timezone, calculation version, and generation timestamp;
- evidence-window start/end and completeness counts;
- actual and counterfactual cost components;
- import, export, throughput, and boundary SoC values;
- site-configuration hash or hashes used;
- an input fingerprint and explicit exclusion/warning codes.

Reports are deterministic materializations, not mutable accounting entries: rerunning a
day with the same inputs preserves the same values. A changed settled interval,
price, telemetry aggregate, configuration, or calculation version changes the input
fingerprint and recomputes the row. `generated_at` is metadata excluded from the input
fingerprint and deterministic value comparison; an identical fingerprint is a no-op that
preserves the existing timestamp. Do not retain copied plan steps merely to keep reports
alive after operational cleanup.

Extend the versioned site-configuration history to include every replay input, including
terminal-value policy, calculation-relevant feature flags, and effective capabilities.
Record a new configuration row whenever those effective values change. The accepted
capability singleton is not historical evidence and is insufficient by itself. This
historization begins in Stage 0, before Stage 1 can change effective limits. Earlier days
without reproducible effective-capability history remain visibly incomplete rather than
being reconstructed from current values.

Adding the report ledger and extending historical assumptions require an explicit schema
version transition from the current schema. Test upgrade with retained actual history,
idempotent startup after migration, and rollback by prior-image/database backup rather
than silently recreating a versioned database.

Schedule report calculation after settled-meter refresh and allow idempotent backfill for
a bounded date range through a service method. The first API is read-only, for example
`GET /api/economics?start=YYYY-MM-DD&end=YYYY-MM-DD`, with a bounded range and daily rows
plus reconciled totals. The dashboard should show the current complete period, coverage,
actual cost, estimated native cost, and estimated savings without suggesting invoice
precision for modeled components.

Each daily counterfactual starts from that day's measured starting SoC. API range totals
are therefore the sum of boundary-normalized daily comparisons, not one continuous native
simulation across the whole range. Expose this aggregation basis in the API. A future
continuous monthly counterfactual would be a different calculation version and metric.

Resolve boundary SoC from an exact valid sample or linear interpolation between valid
samples bracketing the boundary, with each sample no more than 15 minutes away. Do not
extrapolate. Convert each local-day boundary to UTC before selecting intervals; a DST day
therefore contains the actual 23, 24, or 25 elapsed hourly intervals. Missing boundary
SoC or any required hour marks the daily comparison incomplete.

### Reporting acceptance tests

- A hand-calculated import/export fixture exactly matches the actual meter subtotal.
- A hand-calculated energy-balance fixture proves reconstructed total demand, battery
  energy-basis conversion, and native transition outputs.
- The same realized series and configuration produce identical calculation fields and
  input fingerprint without changing the existing generation timestamp.
- Daily totals equal the sum of included interval components and API range totals equal
  the sum of returned daily rows within rounding tolerance.
- Range totals use daily measured starting SoC resets and are not labeled as a continuous
  range counterfactual.
- Missing settlement, tariff, required telemetry, boundary SoC, or applicable
  configuration excludes the affected report window and emits a stable reason code.
- No Sigen grid counter substitutes for a missing Pstryk interval.
- A profitable arbitrage fixture reports positive estimated savings; horizon-edge
  dumping and an uneconomic activation can report negative savings.
- Changing only terminal value changes both comparable paths consistently.
- Holding EV energy fixed gives identical EV demand to actual and native paths and the UI
  does not label the result as EV-scheduling savings.
- Reports survive the existing forecast/run cleanup and recompute after corrected settled
  data arrives.
- Local-day boundaries, DST transitions, negative prices, export revenue, and periods
  spanning a site-configuration change have deterministic coverage behavior.

## Capability reconciliation

### Target behavior

Retain the existing precedence for each equipment rating:

```text
effective = min(valid discovery, configured ceiling)  # both available
effective = valid discovery                            # discovery only
effective = configured fallback                        # fallback only
```

Site import/export limits remain required explicit constraints. The inverter AC limit is
symmetric, so both effective meter limits are:

```text
grid_import_limit_kw = min(site_import_limit_kw, inverter_ac_limit_kw)
grid_export_limit_kw = min(site_export_limit_kw, inverter_ac_limit_kw)
```

Planner transitions, optimiser constraints, intent construction, pre-entry checks, and
physical command clamps must consume those same effective values. Live house demand is
subtracted only at command time; it is not persisted as a capability.

Run read-only discovery on startup and periodically at a conservative cadence in the
existing scheduler. Valid matching evidence refreshes observation time. Unavailable,
malformed, or incomplete evidence retains the accepted snapshot and explicit fallbacks.
A valid changed value or source identity latches drift and blocks only economic writes.
Unavailable or invalid reads after that mismatch must not clear drift; only later valid
evidence with the accepted fingerprint may clear it. Log state transitions rather than
every unchanged poll.

Persist the latched drift fingerprint, mismatching evidence, and first/last observation
times alongside the accepted snapshot. Load that state before scheduling. Restart plus
unavailable discovery must remain blocked until valid exact-match evidence clears the
latch; an in-memory boolean is insufficient.

Complete the status contract so backend and frontend expose:

- discovered and accepted values, source entity identities, units, and timestamps;
- configured ceilings/fallbacks and explicit site constraints;
- effective values, fingerprint, validation errors, state, drift, and control blockers.

No credential, HA token, or unrelated entity state may be serialized. Do not add a
manual approval endpoint. A matching source clears drift automatically. An intentional
equipment replacement uses a documented maintenance command run through the authenticated
deployment path while economic control is stopped; it validates current discovery,
replaces the accepted snapshot, and leaves ordinary startup/recovery free of approval or
re-arming. The command and its database transition require success, invalid-discovery,
and interrupted-operation tests.

### Reconciliation acceptance tests

- Discovery-only, fallback-only, and conservative-minimum resolution cover every rating.
- Zero, negative, NaN, infinite, wrong-unit, unavailable, and missing-required-mode
  evidence never becomes accepted equipment capability.
- Repeated matching periodic discovery does not block control or churn fingerprints; it
  refreshes evidence and logs no repeated transition warning.
- Temporary discovery failure across startup and periodic refresh keeps the last accepted
  limits and reports `cached` when no drift is latched; it never overwrites the accepted
  snapshot.
- A changed valid value or source identity reports drift, appears in status/UI/logs, and
  blocks economic writes while normal collection and planning continue.
- Unavailable or invalid evidence after a valid mismatch remains drift and blocked.
- Mismatch, process restart, then unavailable evidence reloads persisted drift and stays
  blocked until a valid accepted fingerprint returns.
- Returning to the accepted identity and values clears drift without operator action.
- Import and export are both clamped by `min(site, inverter)` in pure transition, MILP,
  intent, and command-path tests.
- Planner and controller receive equal effective battery and meter maxima for the HpeNas
  fixture, preserving its current 6 kW import and export caps.
- Discovery performs no HA writes, and periodic reconciliation cannot overlap itself.

## Solver and action improvements

### Preserve completed safeguards

Do not redesign the already-correct termination policy. Only a proven optimal solution is
actionable, and a newer failed or timed-out attempt continues to supersede an older plan.
Keep the fixed exceptional-activation cost, solver provenance, bounded optional-EV retry,
and fallback behavior covered by regression tests.

### Evidence phase

Persist a bounded, sanitized solver-case snapshot for reproducibility before changing any
optimiser constraint or formulation. It should contain aligned interval inputs, starting state, effective
capabilities, relevant policy/economic parameters, fixed EV slots, solver identity and
limit, and a format version. It must contain no credentials or HA identifiers. Retention
may match the 30-day operational run window; selected regression fixtures belong in the
test suite rather than permanent production storage.

For each current exceptional step, calculate read-only diagnostics against the same
interval forced to native MSC:

- incremental meter import/export caused by the exception;
- requested battery power after current headroom clamps;
- objective improvement of the accepted plan over the constrained-local alternative;
- activation/transition costs already included in each comparison;
- whether the final pre-entry command remains measurably actionable;
- observed activation outcome, meter response, latency, and fallback reason when action
  was attempted.

Prefer a constrained re-solve or another full-horizon comparison over subtracting one
interval's displayed cost: changing the current action changes downstream SoC. Initially
publish and retain these diagnostics without changing authorization.

Use ordinary operation to characterize meter noise, command quantization, verification
margin, command success by requested power, and realized value by activation. Do not
induce charge/export actions solely to collect samples.

### Actuation phase

Only after the evidence window and thresholds are documented. Threshold calibration
requires at least 30 complete no-action intervals and 20 terminal attempted activations
in each direction, spanning at least three local dates. Split each direction's requested
power by its effective maximum into `(deadband, 1/3]`, `(1/3, 2/3]`, and `(2/3, 1]`
normalized bands, with at least five calibration attempts in each band.

For no-action interval duration `dt_hours`, put both measurements on an average-power
basis:

```text
observed_signed_meter_kw = (settled_import_kwh - settled_export_kwh) / dt_hours
native_signed_meter_kw = (native_import_kwh - native_export_kwh) / dt_hours
meter_residual_kw = observed_signed_meter_kw - native_signed_meter_kw
```

Compute the absolute-value 99th percentile by the nearest-rank method. The minimum
meter-effect threshold must be at least:

```text
max(configured telemetry deadband,
    nearest-rank P99 absolute no-action residual + measured command quantization step)
```

Record the battery-command quantization step and source with the evidence dataset, then
convert it to direction-specific meter effect before combining units:

```text
charge_meter_quantization_kw = battery_command_quantization_kw / eta_charge
export_meter_quantization_kw = battery_command_quantization_kw * eta_discharge
```

Use the applicable meter-side value in the P99 threshold equation.

Define one versioned realized-value sample per terminal battery action using that action's
complete settled plan interval. Both paths start at the measured interval-boundary SoC.
The actual path uses settled cash flow, measured stored-energy-basis throughput, and
measured ending SoC. The native path uses the reconstructed realized total demand and one
`LOCAL_MSC` transition. Both use the source run's terminal-value and degradation
configuration:

```text
realized_action_value_pln = native_interval_economic_cost_pln
                          - actual_interval_economic_cost_pln
```

The interval economic costs use the same starting-minus-ending inventory equations as
daily reporting. Include failed activations according to their observed interval outcome;
exclude an action with a stable reason code if settlement, telemetry, configuration, or
either boundary SoC is incomplete. Do not treat excluded or failed actions as zero.

Chronologically split calibration from validation. For each direction, sort candidate
financial thresholds from calibration-set expected values and select the lowest candidate
whose calibration actions at or above it have non-negative mean realized value. Freeze
that candidate while the gate remains diagnostic-only, then collect at least 20 subsequent
qualifying validation actions over at least three local dates. Admission requires a
non-negative one-sided 95% Student-t lower confidence bound on the held-out validation
values:

```text
mean(value) - t(0.95, n - 1) * sample_stddev(value) / sqrt(n) >= 0
```

Pin the percentile and t-distribution implementation and test them with fixed fixtures.
The validation set must not be reused to choose another candidate; changing the candidate
starts a new held-out validation window. If ordinary operation does not provide all
calibration and validation coverage, the corresponding new gate remains diagnostic-only.

Then:

1. Separate telemetry deadband, minimum incremental meter effect, minimum battery
   command, and minimum financial benefit into distinct concepts.
2. Require incremental effect relative to native MSC, not total battery discharge or
   absolute planned meter flow, for both `EXPORT` and `GRID_CHARGE`.
3. Populate `expected_financial_value_pln` from the full-horizon comparison and suppress
   an exception below the measured fixed-benefit threshold.
4. Perform symmetric meter/headroom and actionable-size checks before enabling Remote
   EMS. Recheck after clamping; a command reduced below threshold remains local.
5. Record `suppressed_marginal` with the measured reason and values. Do not silently
   rewrite an exceptional plan step while presenting its remaining SoC trajectory as a
   valid revised plan.
6. Every suppression immediately starts a new planning attempt with the current interval
   fixed to `LOCAL_MSC`. That attempt becomes authoritative before any later interval is
   actionable. If it fails, newest-attempt authority keeps control local rather than
   exposing the original downstream SoC trajectory.

All ambiguity, stale evidence, non-optimal termination, unsupported targets, or
non-actionable effect continues to produce no Remote EMS entry and leaves native MSC in
control.

### Model simplification phase

Simplify only after reporting and action diagnostics provide a comparison corpus:

- pre-screen physically impossible or economically dominated exceptional candidates;
- tighten bounds and remove broad big-M constraints where equivalent bounded constraints
  are proven;
- remove native-dispatch binaries only with transition-parity tests;
- prefer fewer Remote EMS intervals among economically equivalent solutions;
- evaluate another solver only against the same snapshots, termination contract, and
  production time limit.

A candidate formulation is acceptable when every physical invariant passes, each
reference case is optimal under the dual-status rule, objective value is no worse beyond
a documented tolerance, exceptional intervals do not increase for equivalent economics,
and solve-time distribution improves or remains within the current budget. Solver speed
alone does not justify a change in planned behavior.

### Solver and action acceptance tests

- CBC time-limit fixtures with an integer-feasible incumbent remain non-actionable and
  preserve incumbent, bound, gap, and termination evidence.
- An immutable solver snapshot reproduces aligned inputs and the same result within
  numerical tolerance under the pinned solver version.
- A small planned export hidden by house-load coverage has small incremental meter effect
  and is diagnosed, then suppressed only after the actuation phase is enabled.
- Equal-to-deadband and post-clamp-below-threshold commands never enable Remote EMS.
- Grid charge and export have symmetric pre-entry headroom, financial-value, and
  meter-effect tests.
- Suppression is explicit in durable action evidence and cannot expose an older plan.
- A constrained-local comparison includes downstream SoC and terminal value rather than
  only the current interval's cash flow.
- Existing profitable charge/export fixtures remain actionable, and fallback/verification
  fault-injection tests remain unchanged.
- Benchmark snapshots report median, high-percentile, and maximum solve time plus
  exceptional-interval count for old and candidate formulations.

## Delivery sequence

### Stage 0: freeze contracts and fixtures

1. Add deterministic complete/incomplete economic datasets and preserve representative
   solver cases from existing tests and sanitized production evidence.
2. Freeze current HpeNas effective limits, solver termination behavior, newest-attempt
   authority, and action/fallback outcomes in focused tests.
3. Add an explicit additive schema migration for bounded immutable solver cases and
   durable capability-drift evidence before either feature writes state. Test retained
   history, idempotent upgraded startup, and prior-database rollback.
4. Complete the versioned replay-configuration payload and begin recording effective
   capability changes before Stage 1 can change limits.
5. Add the solver-case format and persistence before any optimiser constraint changes.
6. Define stable reporting exclusion codes and calculation versioning.

Exit criteria: no production behavior changes; each later stage has a measurable baseline.

### Stage 1: capability completion

1. Apply the symmetric inverter limit to pure transitions, optimiser constraints, intent,
   and command paths using the frozen cases.
2. Latch drift through unavailable reads, add non-overlapping periodic reconciliation,
   and log state transitions.
3. Complete API/frontend evidence and the drift/recovery test matrix.
4. Remove duplicate runtime resolution only where call-site tests prove one effective
   object has replaced it; keep unrelated cleanup separate.

Exit criteria: planner and controller limits agree, unchanged HpeNas 6 kW import/export
behavior is proven, and drift appears and recovers automatically without stopping
planning.

### Stage 2: read-only economics

1. Separate settled actual cost from modeled counterfactual replay using the corrected
   symmetric transition.
2. Add the report-ledger schema migration and its retained-history/rollback tests.
3. Add deterministic daily report generation, persistence, backfill, API, and UI.
4. Observe report completeness and reconcile actual meter subtotals against Pstryk.

Exit criteria: reports survive operational cleanup, totals reconcile, estimates are
labeled, and reporting has no control-path dependency.

### Stage 3: solver and action diagnostics

1. Collect the Stage 0 reproducible solver cases under bounded retention and promote only
   selected sanitized cases to permanent test fixtures.
2. Compute full-horizon incremental value and meter-effect diagnostics.
3. Correlate diagnostics with durable physical command outcomes and economic reports.

Exit criteria: threshold proposals meet the sample, coverage, residual, and confidence
criteria above using ordinary measured evidence; authorization is unchanged.

### Stage 4: measured action gates

1. Add separately configured, evidence-backed actionable effect and benefit thresholds.
2. Enforce symmetric checks before Remote EMS entry and after command clamping.
3. Persist explicit suppression outcomes and validate downstream-plan handling.

Exit criteria: marginal exceptions remain native without increasing failed useful
actions; profitable reference actions, fallback, lease, and watchdog behavior remain
green.

### Stage 5: formulation benchmark and simplification

1. Implement candidate reductions behind test/benchmark code, not a permanent runtime
   compatibility switch.
2. Compare physical parity, objective tolerance, action count, termination quality, and
   solve-time distribution over the frozen corpus.
3. Replace the formulation only if the acceptance criteria hold; otherwise retain the
   current model and keep the diagnostic improvements.

Exit criteria: the selected production formulation has reproducible evidence and no
weaker safety or termination contract.

## Verification and rollout

Run the complete non-actuating PvOpti gate after each implementation stage:

```bash
make build-dev
docker compose -f compose.dev.yml run --rm --no-deps \
  -v "$PWD/tools:/app/tools:ro" app pytest -q
make lint
make typecheck
make fe-build
```

Stages that change deployment values or HA-rendered restore configuration also require the
relevant `ansible-nas` role tests, HA overlay/watchdog contract tests, rendered-value
comparison, and HA YAML validation. Capability work must never make the watchdog query
PvOpti at runtime.

Deploy one stage at a time through `ansible-nas`. Verify normal status, report coverage,
capability state, solver termination, action evidence, MQTT heartbeat, and watchdog
health. Do not start a second live stack or induce broker, inverter, or path-loss faults.
Rollback across a schema-changing stage restores the prior database backup together with
the prior image and prior generated configuration. A prior image must not open a newer
schema. Do not add permanent old/new behavior switches.

## Completion criteria

- The dashboard and API reconcile actual settled electricity cost and clearly labeled
  estimated battery-control savings over complete periods.
- Missing billing or telemetry evidence reduces visible coverage instead of creating
  invented values.
- Planner, controller, status, and command clamps use one symmetric effective capability
  model, while HA fallback remains fixed and independent.
- Capability drift is visible, blocks only economic writes, and clears automatically when
  accepted evidence returns.
- Every actionable exceptional mode is proven optimal, materially changes the meter,
  exceeds an evidence-backed benefit threshold, and remains actionable after live clamps.
- Marginal actions stay in native MSC without manual intervention; useful reference
  actions and automatic fallback still work.
- Any solver formulation change is justified by reproducible parity, economics, action
  count, and runtime evidence rather than a single anecdotal solve.
