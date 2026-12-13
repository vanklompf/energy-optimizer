# PvOpti design

Single-site home energy manager for a PV + stationary battery + EV setup on the
Pstryk dynamic-pricing tariff. It plans and controls when to charge and
discharge the battery, when to import/export from the grid, and when to run the
EV charger, so that the electricity bill is minimized. Live battery actuation
is the production posture; `dry_run` is the inert default of a fresh checkout.

This is the current design document. How to run it live is
[`OPERATIONS.md`](./OPERATIONS.md). The current simplification sequence is
[`ARCHITECTURE_SIMPLIFICATION_PLAN.md`](./ARCHITECTURE_SIMPLIFICATION_PLAN.md).
Historical/superseded design and plan documents live in [`archive/`](./archive/).
The only other authoritative reference is the empirically verified
[`sigenergy-control-contract.md`](./sigenergy-control-contract.md).

## Premise

- One house, one operator. Not multi-tenant, not a product for third parties.
- The optimiser always runs and produces a plan. Acting on that plan (writing to
  the inverter) is a separate, switchable capability.
- Getting the economics slightly wrong is acceptable. The goal is to save money,
  not to be provably optimal. A bad decision costs a few złoty, not hardware.
- Equipment safety is owned by the inverter and battery BMS, not by this app. See
  [Safety model](#safety-model).

## Site context

| Asset | Value |
|---|---|
| PV | ~7 kWp |
| Battery | Sigen, 18.08 kWh, 8.8 kW charge / 9.6 kW discharge |
| Inverter/site | Sigen Hybrid 6.0 TP2: site import 14 kW, site export 6.6 kW, inverter AC input/output 6.6 kW (6.0 kW nominal) |
| Pricing | Pstryk dynamic hourly tariff (day-ahead horizon, asymmetric) |
| Infra | Home Assistant, Mosquitto (MQTT), reverse proxy |

Battery/PV/SoC/power come from Home Assistant (Sigen integration), read-only:

```
sensor.sigen_plant_battery_state_of_charge
sensor.sigen_plant_battery_power          # >0 charging, <0 discharging
sensor.sigen_plant_pv_power
sensor.sigen_plant_consumed_power
sensor.sigen_plant_grid_import_power
sensor.sigen_plant_grid_export_power
sensor.sigen_plant_ems_work_mode
```

EV entities (charger switch, power, SoC, charging status, faults, charge-to-100
input) are configured through `EO_EV_*`.

## Architecture

One container: Python backend + embedded APScheduler + SQLite, serving a React
SPA through FastAPI. Runs as a single Uvicorn worker because the process owns the
in-process scheduler.

```mermaid
flowchart LR
  pstryk[Pstryk API] --> core
  ha[Home Assistant] --> core
  fcst[Forecast.Solar] --> core
  subgraph container [energy-optimizer]
    core[Collect + Forecast + Optimise + Control] --> db[(SQLite /data)]
    core --> api[FastAPI + SPA]
  end
  core -->|MQTT heartbeat| mqtt[Mosquitto] --> ha
  core -->|"HA service calls (control mode)"| ha
```

| Module | Responsibility |
|---|---|
| `config.py` | Pydantic Settings (`EO_*`), site/battery limits, control gates |
| `capabilities.py` / `sigen_adapter.py` | Rated-sensor discovery, accepted cache, and effective site limits |
| `service.py` | Orchestration: collect telemetry/prices, optimise, EV + battery control, MQTT publish |
| `scheduler.py` | Jobs: collect 1m, EV 1m, battery cadence, heartbeat, prices 15m, optimise on the quarter |
| `mode_optimiser.py` | Rolling-horizon mode MILP and pure native-MSC transition |
| `replay.py` | Planner-neutral realized-cost and native-MSC replay scoring |
| `forecast/*` | PV (Forecast.Solar) and load (settled-history median) |
| `ev.py` / `ev_control.py` | EV flexible-load plan + fail-safe relay decisions |
| `battery_control.py` | Turns the current plan interval into a bounded battery intent (no I/O) |
| `sigenergy_control.py` | Ordered Remote-EMS transaction via HA + physical read-back verification |
| `safety.py` | Plan status + fail-closed `control_authorized` |
| `ha_client.py` | HA state/history reads and controlled service calls |
| `pstryk_client.py` | Dynamic prices + settled meter intervals |
| `action_store.py` / `control_store.py` | Action history, single-owner lease, lockout state |
| `watchdog.py` | Heartbeat health for the independent HA OFF-only fallback |
| `store.py` | SQLAlchemy SQLite persistence |
| `mqtt_publish.py` | Non-retained battery heartbeat + HA MQTT tombstones for removed sensors |
| `web/` | FastAPI REST + OIDC + SPA hosting |

## Data flows

- **Live telemetry**: Home Assistant (Sigen) → `telemetry` / `ev_telemetry`.
- **Prices**: Pstryk dynamic prices (buy/sell) → `prices`; beyond the known
  horizon, prices are padded with a median-by-hour and flagged low-confidence.
- **Billing truth**: settled Pstryk import/export is the *sole* source for billed
  energy and historical load calibration. The app does not substitute Sigen grid
  counters or zero-fill missing settled intervals.
- **Forecasts**: PV from Forecast.Solar with trailing error correction;
  load from a median by (hour, weekday/weekend) over ~28 days.

### Storage (`/data/energy_optimizer.sqlite`)

```
telemetry / ev_telemetry            # live plant + vehicle state
prices / pstryk_meter_intervals     # tariff and settled billing truth
battery_actions                    # lifecycle + authorization + physical evidence
battery_command_events             # append-only entry/fallback command evidence
site_configurations                # dated physical/economic assumptions
forecasts                          # 14-day calibration window
runs / plan_steps                  # 30-day operational plan window, including EV
ev_control_status                  # latest relay decision
controller_state / controller_lease
capability_snapshot                  # last accepted valid equipment discovery
```

Actual history is retained indefinitely. A daily maintenance job removes only old
forecasts, runs, and their plan steps. Schema version 3 adds the capability snapshot;
version 2 added mode and aggregate plan columns through a tested v1-to-v2 SQLite
migration. Legacy source-flow columns remain dormant for the lifetime of existing
databases and are no longer exposed.

Each planning attempt first persists a non-actionable incomplete run. Preparation,
solver, and publication failures (including cancellation) retain a failed outcome
and reason in `safety.planning_outcome`; success atomically replaces the run and
publishes its forecasts and steps. An interrupted attempt remains non-actionable
after restart. Planning is serialized, but does not hold the battery or EV control
locks through forecasting or solving. In-progress planning defers new admissions,
not active battery monitoring or restoration. Completed failures supersede older
scheduled plans; the next successful attempt recovers automatically.
EV readiness deficits are soft commitment constraints within the joint model;
unachievable readiness is reported independently of core plan confidence. Optional
EV charging is a decision rather than a fixed load that requires an infeasibility
retry. Physical infeasibility and unproven solver outcomes remain non-actionable.

### Capabilities

The Sigen adapter reads dedicated rated-capacity and rated charge/discharge sensors plus
the configured Remote EMS mode selector. A single optional configured value per rating
is a conservative ceiling when discovery is valid and the fallback when it is not. The
site import/export constraints and inverter AC limit remain explicit inventory values.
HpeNas uses independent 14 kW meter import and 6.6 kW meter export limits.
The shared PV/battery inverter AC interface is bounded separately at 6.6 kW in
either direction; house and EV consumption do not pass through that converter.

Only a new valid discovery can create capability drift. Unavailable or malformed static
sensors retain the last accepted snapshot and explicit ceilings, so an HA blip is not a
boot gate. Drift blocks economic inverter writes while the optimiser continues producing
normal plans from last-good limits. Live house demand is not a capability; the command
path subtracts it from site import headroom immediately before a charge write.
Failed discovery retries after fresh ordinary HA telemetry collection; successful
recovery clears the current error, retaining its dated history. Invalid/unavailable
reads cannot clear a previously detected valid drift.
Authorization and final writes share efficiency-aware battery-side clamps against
both site meter headroom and shared inverter headroom, using fresh load/PV evidence.
PV offsets converter input during charging and consumes converter output during
discharging. Exhausted headroom
still blocks entry. The final command and reduced remaining-energy target are
persisted without creating a second action for the interval. Forecasts remain
interval averages, not instantaneous command limits; live headroom is checked at
entry even in the first planning slot.

PV-first charging uses the same ordinary battery/converter/site bounds with or
without PV; there is no special mixed-source power ceiling. The total battery
target is not an additional grid-import target: Sigen is expected to replace grid
input with PV as solar rises. Existing source consistency and physical bounds
remain active. Permanent charge-context events freeze forecasts and preceding
telemetry; active/rejected snapshots include model-labelled source-balance evidence
for later production review. See [PV-first charging](PV_FIRST_CHARGING.md).

During verified PV-first charging, an isolated source-balance mismatch gets one
existing monitor cycle (~30 seconds) for fresh power reports to confirm that the
balance recovered. Hard faults still restore immediately, and an unresolved
mismatch cannot carry the charge across the slot boundary. A persistent or
unconfirmed mismatch uses normal fault recovery and cooldown.

Economic power commands are rounded down to the Sigen register's **0.001 kW**
resolution after every clamp. Planner and entry admission require **20 W above**
the configured battery monitoring deadband (normally **0.140 vs 0.120 kW**).
Monitoring tolerates one marginal report (within 20 W of the battery floor or
50 W of the meter-effect floor), waiting for a second distinct source report for
at most 60 seconds. Persistent marginal loss ends the slot without fault cooldown;
missing response normally triggers fault recovery. For an already-verified grid
charge at **95% SoC or higher**, fresh SoC and battery/grid power reports below
both existing response floors (battery charging and grid import), with the normal
charge guards satisfied, end the slot as `charge_near_full_response_ended` without
fault cooldown. This is not a charging cap or proof that the target was reached.
Stale/invalid data, wrong direction and hard-limit violations still use fault
recovery. Every economic exit requires verified local restoration and cannot
re-enter the same slot.

## Optimisation model

Rolling-horizon MILP over aligned 15-minute steps, re-solved every 15 minutes from
measured SoC. Off-boundary replans begin with the remaining-duration current step,
then resume the aligned grid. PV/load forecasts, EV capacity, power limits and costs
use each step's actual `dt_hours`; hourly forecast persistence normalizes partial
coverage back to hourly average energy. EV and battery selectors use actual end-exclusive
step coverage. Battery actions retain one identity per aligned slot, independently of
the model's partial start, so a replan cannot restart a terminal same-slot action.
Before the first write, a replacement plan, an active fault cooldown, or an EV
relay transition can defer entry without spending the slot. The next control
cycle uses the current plan and remaining duration. When EV control is enabled,
entry reads HA's relay state and power reports together: the site meter must
have reported after the relay changed, and an ON relay also needs a post-change
EV power report. A poll timestamp alone does not establish either observation.
Relay verification, inverter entry and physical response verification remain
ordered because the battery power limit depends on the resulting site load.
Successful publication checks current coverage, plan age and plant freshness. Run
timestamps remain attempt-start timestamps; model/publication and source times are
recorded separately. Each interval selects `LOCAL_MSC`, `PV_EXPORT`, `GRID_CHARGE`, or `EXPORT`, plus an
exceptional battery-side command and optional EV slot. It predicts only aggregate
battery and grid energy. A pure transition approximates native MSC by charging forecast
surplus and serving forecast deficit down to the operating reserve.
The MILP enforces that same native dispatch with physical constraints, not an
objective penalty: a full battery or exhausted reserve is normal, not a reason
to enter Remote EMS.

At an expired action's boundary, an adjacent slot with the same direction,
actual command mode and cutoff can continue remotely. It goes through the
existing live authorization, bounded command and physical verification path,
without returning to local mode between slots. One transaction completes the
predecessor and claims the successor as `STARTING`; normal restart/shutdown
restoration therefore still has one current actuator owner. `HANDOFF` evidence
links the slots and explicitly distinguishes continued remote operation from
a verified local restore. Different/local/unavailable plans use normal restoration.
Sampled energy is partitioned at the boundary; continuous delivery during command
verification is retained in the successor's budget. These remain telemetry
estimates, not authoritative settlement energy.

If replacement planning is still running, a healthy existing action may continue
for at most **10 seconds past the original boundary**. The same serialized owner
keeps checking physical power, mode, cutoffs, direction gates, lease and watchdog;
reads are bounded by the remaining grace. This deadline never slides. Slot energy
is partitioned at the original boundary, including delivery during the grace. A
published successor still needs full live authorization. A failed/local/incompatible
replacement, unhealthy observation, lost authority or expired grace restores locally.
Decision-time plan identity and rejection reasons are retained in the event ledger.

Displayed usable-empty and the control minimum are fixed at 0%; neither is an
`EO_*` setting. The BMS owns the physical protection reserve.
`EO_BATTERY_SOC_MIN_PCT` is the only configurable minimum-SoC policy and remains
the planner operating reserve, including for EV load. Action-specific discharge
cutoffs and their verification margins still apply. Local restoration uses a
fixed 0% discharge cutoff, independently of the planner reserve.

### Operating reserve, backup reserve and device discharge cutoff

These are separate concepts, even when their numeric values coincide:

| Setting | Owner and effect |
|---|---|
| `EO_BATTERY_SOC_MIN_PCT` — **operating reserve** | Ordinary planned battery use preserves this SoC. With `EO_BATTERY_CONTROL_BACKUP_SOC_ENTITY` configured, it also supplies the device Backup SoC; there is no second reserve value to drift. |
| **Device backup reserve** (Sigen Backup SoC, register `40046`) | Gateway policy retaining energy for an outage while grid-connected. A configured entity is reconciled with Remote EMS OFF at startup/restoration and before entry, with actual fresh value readback required. |
| **Native/outage discharge cutoff: fixed 0%** | PvOpti and the HA watchdog restore Sigen register `40048` to displayed empty for native operation. This is an internal constant, not a configuration or API setting. The BMS retains its independent protection. |

The first two can express the same intended reserve at different layers, but
must be explicitly reconciled. A 10% planner reserve alone does not override a
15% device backup reserve. For retaining 10% for outages while allowing outage
use down to displayed empty, the intended values are 10% operating reserve,
10% Backup SoC and 0% device discharge cutoff. BMS protection remains independent;
displayed 0% is not electrochemical empty. Exact backup/Remote EMS behavior still
needs confirmation on the installed gateway and firmware.

There is no user-facing native/outage-cutoff setting. Removed local/device
discharge-cutoff environment variables are ignored, and Settings serialization
and schema do not expose them. Backup SoC management is optional for installations
without a Gateway; enable the corresponding HA number entity before configuring it.
Managed reserves must use the device's 0.1% precision. Missing, invalid, stale or
mismatched readback cannot authorize entry/continuation; active remote and native
PV-export monitoring restores locally on drift, and restoration retries
reconciliation automatically.
The API exposes the intended reserve and independently aged observed Backup SoC.
During an economic Remote EMS action, PvOpti still temporarily writes the
action-specific cutoff and enforces its software margin. Every local restoration
and the independent OFF-only watchdog restore 0%; this does not claim that register
`40048` stays at 0% during active Remote EMS or that outage behavior has been tested.
Physical readback diagnostics continue to record the actual register value.
The HpeNas independent watchdog treats loss of confirmed `On Grid` status as an
OFF/local-restoration condition even with a healthy heartbeat, restoring the 0%
cutoff and blocking economic readiness until grid return. Backup SoC remains 10%:
the Gateway, not a software reserve toggle, owns its off-grid semantics.

Signed inverter AC output is usable PV minus battery charge divided by charge
efficiency plus battery discharge times discharge efficiency. Site meter exchange
is house/EV consumption minus that output. The planner and replay enforce both
boundaries independently, account for PV clipping only at physical saturation,
and reject unserviceable demand rather than silently clipping billed import.

Objective (minimise): grid import cost - export revenue + battery-throughput
degradation and exceptional-action margins - terminal stored-energy value. A fixed activation
cost is charged once when each contiguous grid-charge or export session begins, rather than once
per interval. One-way efficiencies are `sqrt(round_trip)`. Mode constraints prohibit simultaneous
exceptional charge/export and aggregate import/export, including at negative prices, while enforcing
battery, site, inverter, reserve, hard-floor, and SoC limits. Terminal value uses the
cheapest real import visible in the horizon after discharge loss and degradation.

The model supports grid-import charging for price arbitrage, battery discharge
to house, and battery export to grid. Local Maximum Self Consumption owns
ordinary load following. A bounded `PV_EXPORT` policy temporarily caps charging at
entry SoC with Remote EMS OFF, letting native MSC export actual PV surplus.
It has no fixed power target or minimum live-export requirement; clouds can still
be served from the battery. See [PV-surplus export](PV_SURPLUS_EXPORT.md) for
device semantics, restoration and production evidence.
PvOpti also actuates bounded `GRID_CHARGE` and
`EXPORT` exceptions. The same two flags decide both whether those modes may
appear in a plan and whether they may be written:
`battery_control_grid_charge_enabled` and `battery_export_enabled` (including
`PV_EXPORT`). They do not
by themselves actuate the inverter; that still needs `EO_MODE=control` and
`battery_control_enabled`.

**EV**: maintain `ev_minimum_target_soc_pct` readiness during the daily local-time
window (`ev_readiness_start_hour=9`, `ev_readiness_end_hour=18`), defaulting to 50%.
Before opening, aim for the separate `ev_morning_target_soc_pct` (100% by default).
Recover the daytime minimum at the earliest eligible intervals. From closing until
the next opening, reserve charging for the morning target **before** optimizing
the battery. Select the cheapest published buy tariffs at or below
`ev_optional_value_pln_kwh` (default 1.00 PLN/kWh), favoring continuous charging
at equal prices. One-off full charging uses the earliest eligible slots instead.
Reserve the full charger power against the forecast house load and site import
limit. The battery may charge alongside the EV or serve it in local mode; the cap
authorizes the tariff, not a particular energy source. A slot finishing at 100%
adds only the remaining EV energy to the meter balance. Insufficient eligible
time leaves a readiness shortfall, without blocking the house plan.

Within the daytime window, charging above the minimum uses a second limit that
falls linearly from the full cap at opening to the configured
`ev_cheap_price_pln_kwh` at closing (default 0.60 PLN/kWh). If the endpoint is
above the cap, the limit stays at the cap throughout the window.
One-off full charging bypasses the daytime taper only.
A fixed-power slot finishing readiness can deliver slightly above the minimum.

Daytime charge options are priced against a no-EV local-dispatch forecast:
incremental grid purchases, forgone export, and the value of any household storage
used or no longer charged. Stored energy is valued using the next forecast
household deficit, available battery export prices, or terminal value, with
modeled battery wear included.
These are slot estimates. When a slot relies on local energy to beat a higher
grid tariff, the joint plan cannot replace it with imports beyond the estimate.
The first solve minimizes readiness deficit; the second preserves that result
and weighs charging toward full against whole-site cost.

For horizons with more than 24 available EV intervals, the joint decisions use a
shortlist: enough earliest, lowest marginal-cost, highest-surplus and cheapest
pre-window intervals to fill the EV under each ranking. Mandatory dwell intervals
are included. The solve is optimal within this candidate set, not a claim of globally
optimal scheduling over every slot. This bounds the scheduling search that previously
caused timeouts. Candidate sets are rebuilt at each replan. Full fixed-power slots
plus one final partial slot preserve charger physics and the 100% energy ceiling.
The solver phases share one wall-time budget. If the economic joint search reaches
its reserved time slice with a feasible incumbent, its EV schedule may be fixed and
the battery/grid problem re-solved in the remaining budget, retaining the previously
proven readiness optimum. This restriction is recorded in `ev_commitment` and run
warnings. An unproven battery solution is never promoted to actionable status; the
restricted final solve must itself finish optimally.

Periodic and post-plan battery-control requests share one routine owner with at most
one pending refresh. Busy requests return without queuing on the actuator lock; the
owner drains the latest refresh using current time and state. Command transactions,
explicit fallback, shutdown and reconciliation still use the existing battery lock.
No detached actuator drain task is created, and watchdog eligibility still depends on
actual controller progress and lease health. Slow bounded transitions may still span
multiple scheduler ticks.

EV availability/SoC changes and full-charge overrides trigger debounced replanning
from the minute collector in addition to quarter-hour planning. Charging retains the
15-minute planning grid (with a remaining-duration first step) and relay minimum dwell times.
Flexible EV demand enters the executable battery/grid plan only with automatic EV control
enabled and fresh observed connection. Continued connection may then be assumed for the
horizon. Unplugged/disabled readiness deficits remain diagnostic, with no hypothetical
EV delivery, readiness reward, dwell constraint or full-charge override in that solve.
`ev_expected_absence_minutes` (30 minutes by default) provides an informational return
estimate from the first retained unplugged observation since the last known connection.
Unknown statuses do not reset that episode; replans and restarts reuse its persisted
anchor. Once missed, the estimate expires instead of admitting future charging or moving
forward at every replan. Reconnection supplies actual availability and starts normal
readiness planning again.

When EV automation is disabled, fresh measured charger power adds fixed demand only to
the current remaining slot, capped at the energy needed to reach 100% from measured SoC.
This is not a relay instruction or a claim of future manual charging. Manual charging
starts/stops trigger debounced replanning, without retriggering on every watt change.
The same added energy is persisted in the load forecast and exposed separately as
`observed_current_slot_ac_kwh`; `planned_ac_kwh` remains scheduled relay charging.
EV power is subtracted from settled site consumption in either control mode when building
the household baseline. Hours without covered charger telemetry are excluded and reported
in load diagnostics, avoiding double-counting manual charging. Billing remains entirely
Pstryk-based.

Each run's existing JSON diagnostics persist `ev_commitment`, including current
readiness, recovery ETA, missing energy, policy values and predicted EV SoC trajectory.
No SQLite schema change is required. The API/UI expose this separately from battery
authorization. Legacy departure configuration is accepted as a start-hour alias;
old surplus-factor and house-battery-fill settings no longer gate production EV charging.

## Control: dry-run vs live

`EO_MODE` selects whether bounded battery intents are written to the inverter.
Direction flags select whether the optimiser may pick `GRID_CHARGE` or either
export policy (`EXPORT` / `PV_EXPORT`).

- **`dry_run` (checkout default)**: nothing is written to the inverter. Compose
  and image defaults stay here so a fresh checkout is inert. Direction flags
  default **off**, so the plan is `LOCAL_MSC` only and the battery loop has no
  exceptional intents to record. To shadow-plan grid charge or export without
  actuation, turn `battery_control_grid_charge_enabled` /
  `battery_export_enabled` on while leaving `EO_MODE=dry_run` (and typically
  `battery_control_enabled=false`). Those intents are computed and recorded as
  `shadow` actions. MQTT no longer publishes recommendation sensors.
- **`control` (production on HpeNas)**: the same direction flags allow both
  planning and actuation of those modes, subject to `battery_control_enabled`
  and fail-closed safety checks. Going live is a config change; see
  [`OPERATIONS.md`](./OPERATIONS.md).

EV relay control is separate: it is governed by `EO_EV_CONTROL_ENABLED` and works
regardless of `EO_MODE`.

## Safety model

The guiding principle: **the inverter and battery BMS are the equipment-safety
authority.** They have independent over-voltage/current/temperature protection
and SoC hard limits. This app cannot physically damage the battery through normal
Remote-EMS commands; the worst realistic app-level failure is a suboptimal bill
or unnecessary battery cycling. The software safety layer therefore exists to
avoid *runaway/nonsense actuation* and to always leave the inverter in a known
good state — not to act as a certified safety system.

### Kept (prevents runaway, leaves equipment in a known state)

- **Ordered Remote-EMS transactions with restore-to-known-limits.** Commands are
  applied in the verified order from the control contract, and on
  fallback/shutdown the inverter is returned to explicit local limits
  (8.8 kW / 9.6 kW, 100% / 0% native cutoffs; 10% Backup SoC on HpeNas) and local self-consumption — never to
  whatever HA happened to report.
  Restoration now starts with **Remote EMS OFF**, before selecting dormant Standby
  and restoring limits. It does not wait in remotely controlled Standby for zero
  power. OFF failure remains unverified and retries; entry/reversal neutral checks
  remain. See the [current transition contract](CONTROL_TRANSITIONS.md).
- **Physical read-back verification.** The Sigen HA integration has a known
  read-back defect, so success requires observing the actual power/mode response,
  not an HTTP 200 or a displayed `0.0`.
  Command entry/updates require three distinct post-write battery reports, not
  three polls of one report. Charge entry and monitoring share the same power/source
  bounds so a downward setpoint change must settle before entry succeeds.
- **Independent OFF-only watchdog.** A heartbeat-driven HA fallback can force the
  inverter back to local control if the app stops; it can only turn Remote EMS
  *off*, never on. Ordinary fallback and HA startup share an OFF-first restore
  loop that retries service failures until local defaults read back. The fallback
  latch blocks economic reentry, not restoration retries; only a fresh heartbeat
  after restoration and with both guards idle can clear it.
  Heartbeat loss also restores a reduced PV-export charge ceiling while Remote
  EMS is already OFF. PV-export restoration requires the expected normal-ceiling
  readback alongside fresh local power; idle battery power alone cannot prove
  that recovery. Unchanged setting timestamps are not poll timestamps.
- **Single-owner lease.** Only one controller instance may actuate at a time.
- **Fail-closed on stale inputs.** Missing/stale telemetry, SoC, prices, or plan
  → no economic actuation (fallback only).
- **Capability drift containment.** A changed valid rated-sensor identity/value blocks
  economic writes; transient rating-sensor unavailability uses the accepted cache.
- **Operator stop is the manual override.** The operator runs
  `docker stop energy-optimizer`; `restart: unless-stopped` keeps it stopped until
  an explicit start. Graceful shutdown performs fallback, and the independent
  watchdog covers a hung or killed process. The app never receives Docker-socket
  access and never stops its own container. Ad hoc inverter or HA changes while
  PvOpti is running are not an override and may be replaced by the next command.
- **FSM discipline.** No direct charge↔discharge flip; transitions pass through
  idle/fallback.
- **Bounded exceptions.** Every `GRID_CHARGE`, `EXPORT` or `PV_EXPORT` action has an explicit
  lifecycle and returns to verified `LOCAL_MSC`; no indefinite Remote EMS
  setpoint is the steady state.

### Dropped (economic-risk theater, removed or slated for removal)

- Magic arm-token string and HA-version-pinned "ack evidence ID" required to
  enter control mode.
- Multi-document, ceremony-based authorization to progress the roadmap.
- Gates that require a real incident to occur before a stage may begin.
- Persistent lockouts that require manual database edits to clear after a
  recoverable fault (replaced by auto-recovering backoff).

The concrete code changes implementing this simplification are in
[`ROADMAP.md`](./ROADMAP.md) Stage 0 (done).

## Web / auth

FastAPI serves the SPA and a read-oriented REST API:

```
GET  /api/status /api/prices /api/plan /api/runs
GET  /api/control/actions
GET  /healthz
```

`GET /api/plan` exposes interval mode, commanded and aggregate battery energy,
aggregate grid import/export, predicted SoC, expected interval cost, EV energy, and
stable reason codes. It does not claim PV/grid/battery source attribution.

The SPA dashboard shows measured live flows, SoC, prices, the aggregate expected plan, EV status,
`LOCAL_MSC`, and the active bounded-action lifecycle. It has no manual or
supervised-re-entry controls.

`/api/status` computes current sample age and serves timestamped cached watchdog
observations without contacting HA. Telemetry collection refreshes this display
cache; actuation authorization still makes its own live checks. Unobserved or
expired evidence is unknown/stale. Polling is serial, abortable, and bounded by a
ten-second timeout; cached samples continue aging visibly during refresh failures.
The API distinguishes planning in progress and MQTT configured/connected/latest
heartbeat broker-acknowledged states. MQTT uses Paho's asynchronous reconnect loop,
including initial broker failure, without bypassing controller-progress or lease
checks. Broker acknowledgement alone does not establish HA watchdog health.

Status projections distinguish historical action failures and verified recovery from
current recovery/lockout conditions. Planner lease/watchdog checks are explicitly
not evaluated in that context. Accepted capability-cache provenance and timestamped
discovery errors are separate from current capability blockers. Price and settlement
refresh health are independent; cached price coverage is computed from SQLite for
the requested horizon and displayed separately from transport success. None of these
display projections changes actuation authorization.

Neutral/local-verification timeouts retain predicate and pending-read diagnostics in
the existing command-event ledger. Settling observations persist distinct source
reports rather than every poll; neutral requires one qualifying report while local
recovery requires three distinct consecutive good battery reports. Diagnostic failure
cannot interrupt cleanup, and thresholds remain those of the commissioned behavior.
Neutral verification is only for entry/reversal, not OFF-first restoration. Failed
entry and verified cleanup have separate evidence flags; the lifecycle reuses a
successful embedded cleanup instead of issuing another restore transaction. Early
monitor rejection guards retain their offending values and source timestamps.

The pinned HA Sigen overlay exposes a recognized Remote EMS mode-register readback
even while Remote EMS is OFF, allowing OFF-first Standby restoration to complete.
It does not mark missing/invalid register evidence available or enable Remote EMS.

OIDC is **optional**. With `OIDC_ENABLED` unset the app is open (dev). In
production it sits behind the operator's reverse proxy and can additionally use
Authentik OIDC (`OIDC_ENABLED`, `APP_URL`, `SESSION_SECRET`, …). OIDC variables
are read without the `EO_` prefix.

## Deployment

Docker-first, single container, non-root, single Uvicorn worker, `/data` volume
for SQLite. Deployed via the ansible-nas `energy_optimizer` role (GHCR pull or
local build). Config comes entirely from `EO_*` env vars; equipment ratings and site
constraints are supplied by deployment inventory rather than image defaults. See
[`.env.example`](../.env.example). Image and Compose defaults are non-actuating;
the HpeNas inventory is what sets live control.
