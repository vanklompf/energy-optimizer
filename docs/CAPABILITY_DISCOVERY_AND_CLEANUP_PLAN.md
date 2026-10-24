# Capability discovery and no-tradeoff cleanup plan

## Goal

Make PvOpti reusable across similar PV, stationary-battery, inverter, and EV
installations without requiring the same physical fact to be configured separately for
the planner, controller, restore path, Ansible deployment, and Home Assistant watchdog.

The implementation should:

- discover trustworthy equipment ratings where the inverter integration exposes them;
- keep installation, contractual, and operator-policy limits explicit;
- calculate one set of effective capabilities used by planning and control;
- preserve fixed, independent HA fallback behavior during app or network failure;
- fail closed rather than silently applying defaults from a different installation;
- remove code and interfaces that have no production behavior or caller;
- preserve current economic behavior, live-control semantics, and stored operational data.

This plan does not remove live battery control, grid charging, export, EV planning, the
HA watchdog, or physical command verification. The mode-level optimizer work is covered
separately by [`MODE_LEVEL_OPTIMIZER_PLAN.md`](./MODE_LEVEL_OPTIMIZER_PLAN.md).

## Design principles

1. **Discovery describes equipment, not permission.** Detecting that an inverter can
   export 6 kW does not authorize export.
2. **The most conservative valid limit wins.** A detected equipment rating is an upper
   bound; an explicit site clamp may reduce it.
3. **Site wiring and contracts are never inferred.** Breakers, DSO export limits, and EV
   circuit limits remain explicit configuration.
4. **Policy is never inferred.** SoC reserve, feature gates, degradation cost, and
   economic margins remain explicit policy.
5. **No live fallback depends on PvOpti being alive.** HA retains fixed restore values and
   can restore local control without querying the app.
6. **No silent capability drift.** A new valid discovery that differs from the last
   accepted snapshot blocks actuation and remains visible in status. Temporary discovery
   unavailability reuses the accepted snapshot or explicit configured fallback.
7. **One adapter owns vendor semantics.** Generic planning and control code consume a
   typed capability object rather than vendor-specific HA entity IDs.
8. **Delete compatibility only when no consumer exists.** Check the frontend, HA, Ansible,
   tests, and stored SQLite state before deleting an API or persistence contract.

## Capability classification

### Discover when available

| Capability | Current Sigen source | Validation |
|---|---|---|
| Battery rated energy | `sensor.sigen_plant_rated_energy_capacity` | finite, positive, expected energy unit |
| Battery rated charge power | `sensor.sigen_plant_ess_rated_charging_power` | finite, positive, expected power unit |
| Battery rated discharge power | `sensor.sigen_plant_ess_rated_discharging_power` | finite, positive, expected power unit |
| Inverter nominal AC power | Vendor adapter entity/register when available | finite, positive, expected power unit |
| Supported Remote EMS modes | Mode selector options | required known modes are present; this is compatibility evidence, not authorization |
| Required telemetry/control surface | HA entity availability and metadata | exact required entities resolve to one selected plant |

Do not use the writable charge/discharge number entities' `max` attributes as equipment
ratings. On the commissioned Sigen installation they advertise 100 kW despite physical
ratings of 8.8/9.6 kW; see
[`sigenergy-control-contract.md`](./sigenergy-control-contract.md#ess-power-limits).

### Keep explicit

| Constraint | Owner | Reason |
|---|---|---|
| Site import limit | Site profile | Determined by service and breakers |
| Site export limit | Site profile | Determined by DSO agreement and protection |
| Optional conservative battery power clamps | Site profile | Wiring, firmware, warranty, or observed plateau may be below rating |
| HA local restore limits and cut-offs | Site profile | Watchdog must restore fixed values without trusting live discovery |
| Operating reserve and hard floor | Operator/site policy | Not equivalent to a device rating |
| Grid-charge/export enablement | Deployment policy | Capability does not grant authorization |
| EV capacity, circuit power, and departure target | EV/site profile | Vehicle and circuit policy |
| Forecast geometry and provider | Site profile | Not an inverter capability |

## Target model

### Vendor-neutral capability types

Add a small capability domain, for example in `capabilities.py`:

```python
@dataclass(frozen=True, slots=True)
class EquipmentCapabilities:
    battery_capacity_kwh: float | None
    battery_max_charge_kw: float | None
    battery_max_discharge_kw: float | None
    inverter_ac_limit_kw: float | None
    supported_control_modes: frozenset[str]
    source: str
    observed_at: datetime
    evidence: dict[str, CapabilityEvidence]


@dataclass(frozen=True, slots=True)
class EffectiveCapabilities:
    battery_capacity_kwh: float
    battery_max_charge_kw: float
    battery_max_discharge_kw: float
    inverter_ac_limit_kw: float
    site_import_limit_kw: float
    site_export_limit_kw: float
```

`EffectiveCapabilities` contains ratings and fixed site constraints only. Forecast or
observed house demand is time-varying operating state: it is subtracted from AC headroom
when constructing the physical command and must not be stored on this object.

`CapabilityEvidence` should retain the entity/register identity, raw value, normalized
unit, timestamp, and validation result. It must not retain secrets.

### Adapter boundary

Introduce an adapter protocol instead of spreading Sigen entity knowledge further:

```python
class EnergySystemAdapter(Protocol):
    async def read_telemetry(self) -> TelemetrySnapshot: ...
    async def discover_capabilities(self) -> EquipmentCapabilities: ...
```

The first implementation is `SigenHaAdapter`. Existing control transaction behavior can
remain in `sigenergy_control.py`; it does not need to be generalized as part of the first
capability-discovery change. A future inverter integration should provide another adapter
rather than adding generic entity-name heuristics.

Configure a plant identity or explicit entity mapping. Do not scan HA and automatically
select the first device that resembles an inverter: multiple plants and renamed entities
make that unsafe for writable control.

### Resolution and precedence

Resolve each effective equipment value as follows:

1. Read and validate the discovered rating.
2. Apply the one optional configured site value as a conservative ceiling.
3. If discovery is unavailable, use that same configured value as the explicit fallback.
4. If neither is available, planning reports a capability error and live actuation is
   blocked.

Conceptually:

```python
effective = min(detected_rating, configured_ceiling)  # when both exist
effective = detected_rating                           # discovery only
effective = configured_ceiling                        # explicit fallback only
```

Do not silently fall back to the current HpeNas defaults. Defaults appropriate for one
installation could become unsafe claims on another.

The inverter AC limit applies in both directions. The effective meter caps remain:

```python
import_cap = min(site_import_limit_kw, inverter_ac_limit_kw)
export_cap = min(site_export_limit_kw, inverter_ac_limit_kw)
```

For HpeNas this is `min(11, 6) = 6 kW` import and `min(6.6, 6) = 6 kW`
export. At command time, subtract observed non-battery house demand from import headroom
before clamping battery charge power. The commissioned battery plateaued around 6.4 kW
against its 8.8 kW rated charge power; retain the explicit 8.8 kW rating ceiling and the
independent inverter AC clamp rather than replacing either with the observed plateau.

### Configuration shape

Replace duplicated planner/control values with these categories:

- one optional configured ceiling/fallback per detected equipment rating;
- required site constraints;
- operator policy;
- control timing and verification behavior;
- vendor adapter/entity mapping.

Planner and controller code should receive `EffectiveCapabilities`; they should not each
read parallel `Settings` fields. In particular, remove separate
`battery_control_max_charge_kw`, `battery_control_max_discharge_kw`, and control-side grid
caps after all callers use the effective object.

Local restore values remain fixed site-profile values because both PvOpti and the
independent HA watchdog require them. They are not another planner capability. The
deployment layer must render the same site-profile values into:

- PvOpti environment/configuration for verified fallback;
- HA watchdog automation/template configuration;
- deployment assertions.

## Capability state and drift

Store the last accepted capability snapshot in the existing SQLite database or a small
single-row table. Persist normalized values, source identities, observation time, and a
stable fingerprint.

On startup:

1. Load the last accepted snapshot as a cache before starting live scheduling.
2. Attempt discovery and validate values and required control modes.
3. Resolve effective capabilities from a valid matching discovery, the accepted cache,
   and each rating's explicit configured ceiling/fallback.
4. Compare the normalized fingerprint only when the new discovery is valid.
5. Continue automatically when values are unchanged. If discovery is unavailable or
   malformed, retain the accepted snapshot and effective limits; do not create drift.
6. Treat a changed valid rating or source identity as `capability_drift` and block only
   economic actuation. Continue collecting data and producing the normal plan with the
   last-good effective limits.

Avoid a permanent manual approval ceremony. Drift should clear automatically when the
source returns to the accepted identity/value. A deliberate equipment change is handled
by updating the site profile or resetting the stored snapshot through a documented,
authenticated maintenance operation.

`/api/status` should expose:

- discovered values and source identities;
- configured ceilings and site constraints;
- effective values;
- validation warnings/blockers;
- capability fingerprint and drift state.

Never expose HA tokens or other credentials.

## Implementation stages

### Stage 0: inventory and behavior baseline

1. Record every current read of battery capacity, charge/discharge power, inverter limit,
   site limits, and local restore values.
2. Record every duplicate value in PvOpti defaults, `.env.example`, the Ansible role,
   HpeNas inventory, HA watchdog YAML, templates, and tests.
3. Add focused tests for the existing effective limits at HpeNas values. These freeze
   behavior during the configuration migration, not the old configuration shape.
4. Add tests proving that site import/export constraints and feature gates remain
   independent from equipment ratings.
5. Capture the current `/api/status` shape and all frontend fields that consume it.
6. Verify the three rated Sigen sensors on the HA emulator and document their units and
   unavailable/malformed behavior. Do not query the live system from tests.

Exit criteria:

- all capability and restore-value consumers are known;
- current HpeNas planning/control limits have regression tests;
- no production behavior has changed.

### Stage 1: read-only capability discovery

1. Add `EquipmentCapabilities`, evidence types, validators, and adapter protocol.
2. Implement Sigen discovery using the dedicated rated-capacity and rated-power sensors.
3. Add optional inverter AC capability discovery only if a trustworthy dedicated source
   exists. Otherwise leave it unknown and require explicit configuration.
4. Validate numerical values, units, source entity identity, and required mode options.
5. Add capability discovery to startup and status reporting without changing any planner
   or controller input.
6. Log differences between discovered values and current configured values.

Tests must cover:

- all capabilities present;
- one or more unavailable;
- malformed, NaN, infinite, zero, and negative values;
- wrong or absent units;
- values above/below configured ceilings;
- missing required Remote EMS modes;
- multiple plants are never selected implicitly;
- no HA writes occur during discovery.

Exit criteria:

- discovery runs read-only in dry-run and control deployments;
- current configured behavior remains authoritative;
- discrepancies are observable but do not yet alter commands.

### Stage 2: effective capability resolution

1. Add the pure resolution function producing `EffectiveCapabilities`.
2. Change each equipment-rating setting to one optional ceiling/fallback field with no
   installation-specific application default.
3. Keep site import/export limits required and explicitly named as site constraints.
4. Pass one effective object into planning, EV planning, battery intent construction,
   control authorization, and physical command clamping.
5. Derive planner and controller battery maxima from the same effective values.
6. Keep local restore values separate and explicit.
7. Clamp meter import/export by the inverter AC limit in both directions, and subtract
   observed house demand only at command time.
8. Extend solver input snapshots with discovered, configured, and effective values so a
   plan remains explainable.

Tests must prove:

- discovery-only resolution;
- override-only fallback;
- conservative minimum when both are present;
- missing required capability blocks control;
- a discovered rating cannot increase an explicit site ceiling;
- planner and controller receive identical effective equipment limits;
- HpeNas produces the same effective values as before migration.

Exit criteria:

- no planner/control duplicate maximum remains in runtime use;
- all existing HpeNas control scenarios produce unchanged clamps and restore behavior;
- live control fails closed when required capability resolution fails.

### Stage 3: capability persistence and drift handling

1. Persist the normalized capability snapshot and fingerprint.
2. Load it before the scheduler starts, alongside existing battery-action startup
   reconciliation, but do not use it as a boot gate.
3. Add `capability_drift` and unresolved-capability actuation blockers. Unavailable or
   invalid discovery is status evidence, not a blocker when cache/fallback resolution is
   complete.
4. Continue telemetry, prices, forecasts, the optimiser, API, UI, and normal plan
   persistence while economic actuation is blocked. Do not replace plans with empty or
   specially shaped "degraded" plans; existing dashboard and MQTT contracts stay stable.
5. Prevent a transient unavailable or invalid state from overwriting the last accepted
   fingerprint or last-good effective limits.
6. Add authenticated maintenance support for an intentional equipment replacement only
   if updating deployment configuration cannot express the change cleanly.

Tests must cover restart, transient HA unavailability, restored matching values, genuine
drift, database persistence, and no actuation before reconciliation completes.

Exit criteria:

- unexpected equipment/source changes cannot silently alter live command limits;
- ordinary unchanged restarts require no operator action;
- drift is visible in API, UI, logs, and control blockers.

### Stage 4: Ansible and HA single-source site profile

This stage spans the `ansible-nas` and `AnsibleNasConfigs` repositories.

1. Define one site-profile set of import/export constraints, one ceiling/fallback per
   equipment rating, and local restore values.
2. Render those values into the PvOpti container environment.
3. Convert the HA watchdog file to an Ansible-managed template, or otherwise generate it
   from the same variables without making HA depend on PvOpti at runtime.
4. Render the same values into watchdog readiness checks and contract tests.
5. Keep watchdog restore values concrete in deployed HA YAML so fallback works while
   PvOpti is stopped or unreachable.
6. **Done (architecture simplification Step A).** One deployment flag per
   direction (`battery_control_grid_charge_enabled`, `battery_export_enabled`)
   drives both planner and actuator. `allow_grid_charging` /
   `allow_battery_export` are deleted. Dry-run with the flags off plans
   `LOCAL_MSC` only.
7. Update role assertions to compare site constraints, discovered ceilings where
   available, restore values, and SoC ordering.

Do not make HA read PvOpti's database or API to obtain fallback limits. Do not make
watchdog fallback depend on rated sensors being available during HA startup.

Exit criteria:

- each fixed site/restore value is authored once in deployment configuration;
- deployed PvOpti and HA receive identical restore values;
- the OFF-only watchdog remains independently operational;
- the watchdog contract tests remain green.

### Stage 5: remove migrated configuration

1. Delete obsolete duplicated settings only after all runtime callers use effective
   capabilities or the site profile.
2. Remove corresponding `.env.example`, Compose, Ansible default, role mapping, inventory,
   validator, and test entries.
3. Do not retain legacy environment aliases unless an external deployment still uses
   them. This is a controlled single-operator deployment, so migrate deployment and code
   together.
4. Update `DESIGN.md`, `OPERATIONS.md`, role documentation, and status examples.

Exit criteria:

- one physical fact has one owner;
- every remaining setting has a production caller;
- no HpeNas-specific rating survives as a generic application default.

## No-tradeoff cleanup stream

These changes are independent of capability discovery and should land as small commits.
Run the complete gate after each deletion. Do not combine all cleanup into one large
change.

### Cleanup A: delete supervised-reentry remnants

Current operating policy has no manual or supervised re-entry path, but remnants remain
in `safety.py` and `control_store.py`.

1. Confirm there is no production caller, API route, frontend control, or persisted active
   value using `evaluate_reentry_baseline`, `BaselineSample`, `BaselineReport`, or the
   `supervised_reentry_*` prefixes.
2. Add a one-time startup normalization only if existing database rows can leave the
   current controller in one of those obsolete states. Otherwise do not add compatibility
   code.
3. Delete the types, evaluator, state helpers, constants, and tests that only preserve
   supervised re-entry.
4. Remove stale documentation references.

### Cleanup B: reduce duplicate authorization code

`safety.py` contains live-control blocker machinery while the battery loop performs the
actual production authorization separately.

1. Prove which implementation authorizes live commands through call-site tests.
2. Keep one production authorization function and one blocker vocabulary.
3. Prefer moving a pure shared evaluator behind the battery loop rather than maintaining
   two lists.
4. Preserve every currently active blocker: mode, feature gate, lease, watchdog, current
   interval, real/current price, telemetry/SoC freshness, capability validity, and recent
   command failure/backoff.
5. Delete fields and tests that cannot influence a production decision.

This cleanup is complete only when fault-injection control tests show identical allow/deny
results and reason codes.

### Cleanup C: remove unwired price padding

1. Confirm `pad_prices` has no production caller and the planner intentionally uses only
   published Pstryk intervals.
2. Delete `forecast/price.py`, its export, and tests that only exercise the dormant
   algorithm.
3. Correct `DESIGN.md` statements claiming runtime price padding.
4. Keep the existing minimum-known-price warning and terminal salvage behavior.

If variable-horizon planning is no longer desired, wire padding as a separately reviewed
feature instead of preserving dormant code.

### Cleanup D: remove runtime-unused control-aware simulation

1. Confirm `simulate_control_aware` and its dedicated types have no report, API, CLI, or
   frontend caller.
2. Delete that path and tests that call it directly.
3. Keep simulation functions used by current daily reports.
4. Do not remove counterfactual reporting under the label of no-tradeoff cleanup.

### Cleanup E: resolve stale shadow observations

The dry-run battery path currently returns a shadow result without persisting the
`ControlAction` shape queried by `/api/control/shadow-observations`.

1. Confirm the endpoint receives no current rows and has no frontend or HA consumer.
2. If shadow evidence is not an active requirement, remove the endpoint,
   `shadow_observation.py`, serializers, and dedicated tests.
3. Update `DESIGN.md` so dry-run documentation describes what is actually persisted.
4. If a current consumer exists, repair persistence in a separate feature change; do not
   classify that as cleanup.

### Cleanup F: remove placeholder and unused MQTT fields

1. Remove `actual_cost_today` and `missed_opportunity_today` discovery entities while
   their runtime values are hardcoded to zero. Publish them later only when backed by real
   calculations.
2. Reduce `BatteryControlMqttState` to fields included in its payload, unless a current HA
   consumer requires the omitted fields to be published.
3. Publish retained empty discovery configs for removed entities during one deployment so
   HA deletes stale MQTT entities.
4. Remove compatibility aliases such as `SENSORS` only after tests and external imports
   confirm they have no consumer.

### Cleanup G: remove structurally empty report fields

1. Confirm `load_forecast_mae_kwh` is always `None` because load forecast rows are skipped.
2. Remove it from new API/domain output and frontend display if unused.
3. Preserve the existing SQLite column unless rebuilding/migrating the table provides
   concrete value; an unused nullable column is cheaper and safer than a SQLite migration.
4. Remove computation scaffolding and tests that imply the metric exists.

### Cleanup H: remove unused dependencies and helpers

1. Verify imports and build/runtime use of Alembic, pandas, and direct `itsdangerous`.
2. Remove dependencies with no application, migration, tool, or transitive pinning need.
3. Verify and delete production-uncalled control-store helpers individually.
4. Rebuild the runtime image and inspect startup, package imports, and image size.

Do not remove SQLAlchemy or migration compatibility code merely because Alembic is not
active; existing SQLite databases still require deliberate schema handling.

### Cleanup I: align HA watchdog documentation

1. Correct references to "both watchdog automations"; the current contract contains
   heartbeat ingest, fallback, and HA-start guard automations.
2. Keep the distinction between the three automations and the readiness template clear.
3. Ensure PvOpti operations docs, HA comments, role docs, and contract tests use the same
   terminology.

### Cleanup J: consolidate controller state and action persistence separately

`BatteryActionRow`, `ControlAction`, `ControllerStateRow`, `ActionStatus`, and
`ControllerState` overlap, but deleting one is not a simple dead-code cleanup because
restart reconciliation and historical API data depend on them.

Treat consolidation as a dedicated behavior-preserving migration:

1. Define the single target action lifecycle and derived high-level status.
2. Map every existing state and terminal result.
3. Preserve startup recovery, fallback evidence, cooldown, lease behavior, API history,
   and current dashboard semantics.
4. Read old rows while writing only the new representation during one compatibility
   release if persisted production data requires it.
5. Remove old writes first, then old reads after the deployed database has crossed the
   compatibility boundary.

This is last because it has the highest regression risk and is not required to obtain the
capability/configuration simplification.

## Cross-repository deployment sequence

1. Add all HpeNas ratings and site constraints to `AnsibleNasConfigs`, then deploy
   read-only discovery and status reporting with those settings still authoritative.
2. Observe discovered versus configured ratings through normal operation; do not perform
   new inverter characterization solely for this change.
3. Deploy effective capability resolution with the inventory values acting as ceilings
   when discovery is valid and fallbacks when it is not, proving identical HpeNas
   behavior. Never deploy optional application settings before their inventory values.
4. Add persistence/drift blocking.
5. Deploy the Ansible/HA site-profile templating and verify rendered values before HA
   restart.
6. Remove duplicate old configuration only after both repositories consume the new model.
7. Land no-tradeoff cleanup commits independently throughout the sequence, except state
   consolidation, which follows capability migration.

Rollback is deployment of the previous PvOpti image and previous generated HA
configuration. Do not add a permanent runtime old/new capability resolver switch.

## Verification

### PvOpti gate

Run the supported non-actuating gate:

```bash
make build-dev
docker compose -f compose.dev.yml run --rm --no-deps \
  -v "$PWD/tools:/app/tools:ro" app pytest -q
make lint
make typecheck
make fe-build
```

Add focused tests for capability discovery/resolution, startup reconciliation, control
blocking, status serialization, solver/controller limit agreement, and malformed HA
states.

### HA and Ansible gate

- Render the HA watchdog template using HpeNas values and compare the resulting restore
  commands with the current deployed contract.
- Run the relevant Ansible role tests in `ansible-nas`; inventory-repository tests have been removed.
- Validate Home Assistant YAML before deployment.
- Verify that the rendered watchdog contains no path that enables Remote EMS.
- Verify that PvOpti and HA receive the same local restore values.

### Deployment observations

After each live deployment, verify through existing status and telemetry:

- detected, configured, and effective ratings match expectations;
- current plan limits are unchanged for HpeNas;
- watchdog readiness and acknowledgement remain healthy;
- startup reconciliation reaches local safe state before actuation;
- grid charge/export commands remain clamped to effective and site limits;
- fallback restores the fixed site-profile values;
- no removed MQTT entities remain stale in HA.

No new destructive or path-loss characterization is required.

## Completion criteria

- PvOpti can start against a similar Sigen installation and discover battery capacity and
  rated charge/discharge power without HpeNas defaults.
- Unknown or contradictory capabilities never silently enable live control.
- Site import/export limits, policy, and permissions remain explicit.
- Planner and controller use one effective capability object.
- HA fallback values remain fixed, independent, and authored once in deployment config.
- `/api/status` explains discovered, configured, and effective values and any blocker.
- No production behavior depends on supervised re-entry, dormant price padding,
  test-only control replay, stale shadow observations, placeholder MQTT metrics, or
  unused dependencies.
- Existing live action recovery, lease, watchdog, verification, and historical data remain
  intact.
- Documentation across PvOpti, Ansible, and HA describes the deployed behavior accurately.
