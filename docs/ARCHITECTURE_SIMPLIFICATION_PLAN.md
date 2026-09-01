# Architecture simplification plan

Status: Steps A, B1, C, D1, and D2 implemented in code (not deployed). Remaining
steps are B2, D3, D4, and E. Live control stays on. This is a sequence of small
deletions and alignments, not a new control model.

Read [`DESIGN.md`](./DESIGN.md) first. How to run live is
[`OPERATIONS.md`](./OPERATIONS.md). The empirically verified write contract is
[`sigenergy-control-contract.md`](./sigenergy-control-contract.md). This plan
implements the ranked sequence from the 2026-08-31 architecture review. It does
not reopen the mode-level optimiser
([`MODE_LEVEL_OPTIMIZER_PLAN.md`](./MODE_LEVEL_OPTIMIZER_PLAN.md), done) and it
does not grow vendor-neutral capability discovery. The overlapping leftover in
[`CAPABILITY_DISCOVERY_AND_CLEANUP_PLAN.md`](./CAPABILITY_DISCOVERY_AND_CLEANUP_PLAN.md)
is Stage 4 (templated HA restore) and Cleanup A / F (re-entry remnants, unused
MQTT fields). Do those slices here; do not continue the “reusable across
installations” product goal.

## Goal

Shrink the envelope around a 15-minute `GRID_CHARGE` / `EXPORT` write so the
running system matches the design premise: one house, one operator, BMS owns
equipment safety, a bad decision costs a few złoty.

After this sequence:

- live actuation still requires `EO_MODE=control` and `battery_control_enabled`;
- grid-charge and export are each one feature switch, used by both planner and
  actuator;
- MQTT is not a recommendation bus;
- 8.8 / 9.6 kW and 100 / 15% cut-offs are authored once in HpeNas inventory;
- production-dead re-entry types and env-configurable mode strings are gone;
- `/api/status` `effective_state` is an explicit projection of persisted
  action/controller state, lockout, and recovery — not a second dashboard
  vocabulary.

## Non-goals

- Do not change Remote-EMS command order, physical verification, fallback, or
  the OFF-only watchdog’s authority to turn Remote EMS **off**.
- Do not add a PvOpti Modbus write path. `tools/sigen_raw_diagnostic.py` stays
  read-only. HA remains the only writer.
- Do not remove grid charging, export, EV planning, or live control.
- Do not add gates, arm tokens, or attended-only restrictions.
- Do not build an `EnergySystemAdapter` platform or treat capability drift as an
  operator product.
- Do not reopen explicit-flow optimisation.
- Do not delete the single-owner lease in this sequence. It is cheap; dropping
  it is a later optional one-liner, not a safety change.
- Do not combine all five steps into one commit or one deploy.

## Why this is simpler

The container shape is already right: one Uvicorn worker, SQLite, APScheduler,
mode MILP, SPA. Extra machinery is leftover from attended commissioning
(dual planner/actuator flags, MQTT “dry-run recommender” sensors) and from
copying the same restore numbers into app env, role defaults, and static HA
YAML. Physical verify and the independent watchdog stay because the Sigen HA
number entities still lie.

## Constraints that apply to every step

1. Ordinary tests, `make lint`, `make typecheck`, and `make fe-build` stay
   non-actuating. Do not contact the live inverter from pytest.
2. Deploy only via ansible-nas to HpeNas. Never start a second Compose stack
   against the live site.
3. After a step that changes live env, watchdog YAML, or control labels, deploy
   and confirm `/api/status` still reports `watchdog_healthy`, lease held, and
   clear lockout before leaving the system unattended.
4. Prefer deleting tests that only asserted removed ceremony over rewriting them
   to keep the old names alive.
5. Pin image/app behaviour in AnsibleNasConfigs inventory, not in role
   `defaults/main.yml` beyond inert fallbacks.

## Current baseline (do not regress)

| Piece | Keep |
|---|---|
| Mode MILP `LOCAL_MSC` / `GRID_CHARGE` / `EXPORT` | Yes |
| Ordered Remote-EMS transaction + physical power/mode verify | Yes |
| Restore to explicit local limits, never HA displayed `0.0` | Yes |
| OFF-only HA watchdog | Yes |
| Fail-closed on stale telemetry, SoC, prices, or plan | Yes |
| No charge↔discharge flip; Standby dwell first | Yes |
| Settled Pstryk as billed-energy source | Yes |
| `restart: unless-stopped`; operator stop is `docker stop` | Yes |

HpeNas live gates today:

```yaml
energy_optimizer_mode: control
energy_optimizer_battery_control_enabled: true
energy_optimizer_battery_control_grid_charge_enabled: true
energy_optimizer_battery_export_enabled: true
```

`energy_optimizer_allow_grid_charging` and `energy_optimizer_allow_battery_export`
were already forced equal to those two direction flags by Settings validation
and by the energy_optimizer role assert. Step A removes that duplicated pair.

---

## Step A — one flag per direction

**Status: implemented.** Planner and actuator read the same two booleans.

Dry-run/shadow semantics after this step: a fresh checkout (`EO_MODE=dry_run`,
direction flags off) plans `LOCAL_MSC` only and records no exceptional shadow
intents. Shadow-planning `GRID_CHARGE` / `EXPORT` requires the direction flags
on while remaining in `dry_run`; that still does not write the inverter.

**Keep as the live switches**

- `EO_BATTERY_CONTROL_GRID_CHARGE_ENABLED` /
  `energy_optimizer_battery_control_grid_charge_enabled`
- `EO_BATTERY_EXPORT_ENABLED` / `energy_optimizer_battery_export_enabled`

**Delete**

- `EO_ALLOW_GRID_CHARGING` / `allow_grid_charging` /
  `energy_optimizer_allow_grid_charging`
- `EO_ALLOW_BATTERY_EXPORT` / `allow_battery_export` /
  `energy_optimizer_allow_battery_export`
- `_validate_battery_control_armed` clauses that require planner flag ⇒
  actuator flag
- Role assert that the two pairs are equal

**Wire**

- `ModeOptimiserParams.allow_grid_charging` / `allow_battery_export` become
  the remaining actuator flags (rename the dataclass fields in the same change
  if call sites are few; otherwise assign from the actuator flags and delete
  the Settings fields).
- `intent_from_plan_mode`, `battery_loop` gate checks, and
  `sigenergy_control` keep checking the actuator flags only — they already do.
- Ansible role still maps the two remaining flags into the container env.
- HpeNas inventory drops the `energy_optimizer_allow_*` keys.
- `.env.example`, role docs, `DESIGN.md`, `OPERATIONS.md`, `ROADMAP.md`
  current-state bullets.

**Tests**

- `tests/test_config.py`: control mode no longer requires a second pair.
- `tests/test_mode_optimiser.py`: export/charge off still suppresses those
  modes.
- `tests/test_battery_control.py` and loop tests: unchanged semantics, updated
  Settings constructors.
- Delete tests whose only assertion is “planner flag without actuator flag
  raises”.

**Exit**

- Grep finds no `allow_grid_charging` / `allow_battery_export` Settings or
  Ansible variables.
- Dry-run checkout can still plan charge/export recommendations when the
  direction flags are true and `EO_MODE=dry_run`.
- Live control on HpeNas still uses the two remaining flags; no extra inventory
  keys.

**Deploy:** energy_optimizer only (env key removal). Watchdog YAML unchanged.

---

## Review corrections (apply to remaining steps)

These replace the corresponding instructions below. They were found against
the live control path, HpeNas inventory, and existing tests.

1. **Step C — ready is not idle-restore kW.** Template inventory numbers into
   fallback writes, ingest unlatch, and the existing ready cut-off compares.
   Do not add local 8.8/9.6 kW compares to `watchdog_ready`. Active commands
   replace those limits with bounded command kW
   (`sigenergy_control.py` charge/export writes). Ready must stay true during
   authorized Remote EMS (`test_pvopti_watchdog_contract.py`).
2. **D4 — observational EV is the HpeNas mode.** `ev_control_enabled: false`
   means no Shelly writes, not “no EV work”. Shadow planning with the relay
   disabled is tested (`tests/test_service.py`). Keep telemetry, MILP EV
   slots, and the dashboard EV panel. Do not pass `ev=None` into the
   optimiser as a side-effect of the relay flag.
3. **Step E — persisted labels, not dashboard aliases.**
   `ENTERING_REMOTE`, `REMOTE_GRID_CHARGE`, `REMOTE_EXPORT`,
   `RESTORING_LOCAL`, and `LOCAL_MSC` are written to the singleton
   `controller_state` row and emitted by `/api/status`. `PREFLIGHT` is
   mostly a transient `ControlResult` value. Define `effective_state` as a
   projection from `ActionStatus`, action kind, lockout, and recovery
   *before* deleting labels, and migrate or normalize the existing row.

---

## Step B — MQTT is not a recommender

Do this as two commits if desired; do not mix B2 into B1.

### B1 — drop recommendation discovery (required)

**Status: implemented.** MQTT publishes heartbeat and availability LWT. On connect
it writes empty retained discovery configs (tombstones) for the old recommendation
and `battery_control_state` entities, plus empty retained payloads on the old
state topics. HA MQTT discovery no longer creates next-action / profit /
confidence sensors.

**Outcome:** MQTT publishes heartbeat (and, until B2, optional battery control
state). HA MQTT discovery no longer creates next-action / profit / confidence
sensors. `BatteryControlMqttState` only has fields that appear in the payload.

**Delete or stop publishing**

- `RECOMMENDATION_SENSORS` and `RECOMMENDATION_BINARY_SENSORS`
- `RecommendationState` and `Service._publish_recommendation`
- Unused `BatteryControlMqttState` fields (`battery_control_effective`,
  `battery_control_last_result`, `battery_control_blockers`,
  `battery_control_armed`, `battery_control_lease_held`,
  `battery_control_watchdog_healthy`) unless B1 also publishes them — it
  must not
- Device `model: "dry-run recommender"` string; use a neutral model name or
  omit

**Keep**

- Non-retained `energy_optimizer/battery_control/heartbeat` (watchdog ingest
  topic)
- Availability LWT on `<node>/status` until B2 proves it unused
- Optional retained `battery_control_state` only if a current HA entity
  consumes it; grep AnsibleNasConfigs before keeping it. If nothing reads it,
  stop publishing that too.

**HA leftover entities**

- One deploy should publish empty retained discovery configs for removed
  object IDs so HA deletes stale MQTT entities (same approach as capability
  Cleanup F), then stop publishing them.

**Tests**

- Rewrite `tests/test_mqtt_discovery.py` around heartbeat (+ remaining state
  topic if any).
- Service tests that built `RecommendationState` drop that path.

**Exit**

- Grep in AnsibleNasConfigs finds no `sensor.energy_optimizer_next_action`
  (or equivalent MQTT entity) consumers — already true as of the review;
  keep it true.
- Watchdog ingest still updates `input_datetime.pvopti_battery_control_last_heartbeat`.

### B2 — heartbeat over HA REST (optional, after B1 is boring)

**Outcome:** PvOpti writes the watchdog ack datetime through the existing HA
REST client. Mosquitto is no longer on the control path. MQTT can default off.

**Do**

- Add an idempotent HA `input_datetime.set_datetime` write for
  `battery_control_watchdog_ack_entity` on the existing heartbeat cadence.
- Store Europe/Warsaw wall-clock the same way the ingest automation does
  today (`pvopti_battery_watchdog.yaml` comments explain why).
- Remove the MQTT heartbeat publish and the ingest automation’s MQTT trigger
  **only after** REST writes are observed in HA and `watchdog_healthy` stays
  true across a process restart.
- Keep the fallback automation’s `time_pattern` silence detection; it already
  keys off the datetime helper, not MQTT.
- Drop `FakeHaWatchdog` from `watchdog.py` if the YAML contract tests already
  pin fallback order (`AnsibleNasConfigs/tests/test_pvopti_watchdog_contract.py`).
- Role: stop injecting `EO_MQTT_*` once `mqtt_enabled` is false in inventory.
  `.env.example` defaults `EO_MQTT_ENABLED=false`.

**Do not**

- Make the watchdog call PvOpti’s API.
- Rely on MQTT LWT as the dead-app signal. Expiry of the datetime is the
  signal; that is already how silence is detected.

**Exit**

- Killing the container still latches fallback within
  `battery_control_heartbeat_expiry_seconds`.
- `test_pvopti_watchdog_contract.py` still forbids any path that turns Remote
  EMS on.
- energy_optimizer container has no MQTT env in the live inventory.

**Deploy:** energy_optimizer, then homeassistant if ingest YAML changed. Confirm
watchdog_healthy before and after a `docker stop` / start cycle.

---

## Step C — one source for restore kW and cut-offs

**Status: implemented.** HpeNas inventory is the source. HA YAML is staged with
`__EO_RESTORE_*__` placeholders and substituted with `ansible.builtin.replace`
so Home Assistant `{{ }}` is never run through Ansible Jinja. Ready compares
cut-offs only; it does not require local-restore kW. PvOpti local-restore
Settings default to unset and are required when `mode=control` or
`battery_control_enabled`.

**Outcome:** 8.8 kW charge, 9.6 kW discharge, 100% charge cut-off, and 15%
discharge cut-off are authored once in HpeNas inventory and rendered into
PvOpti env, watchdog fallback writes, and ingest unlatch. Ready-template
cut-off compares use the same inventory cut-offs. Ready does **not** gain
kW equality checks: those would disagree with live command limits.

This **is** capability-plan Stage 4, scoped to restore values only. Discovery
stays a sanity check. Do not make watchdog fallback read rated sensors or
PvOpti’s database.

**Source of truth (already present)**

```text
energy_optimizer_battery_control_local_charge_limit_kw
energy_optimizer_battery_control_local_discharge_limit_kw
energy_optimizer_battery_control_local_charge_cutoff_pct
energy_optimizer_battery_control_local_discharge_cutoff_pct
```

HpeNas also has matching `energy_optimizer_battery_max_charge_kw` /
`_discharge_kw`. Role asserts already require local restore ≤ those ratings.
Keep that. Do not invent a third “site profile” object.

**Today’s copies to eliminate**

| Location | What is hardcoded |
|---|---|
| `AnsibleNasConfigs/HpeNas/homeassistant/automations/pvopti_battery_watchdog.yaml` | `8.8` / `9.6` / `100` / `15` in ingest unlatch and fallback writes |
| `AnsibleNasConfigs/HpeNas/homeassistant/templates/pvopti_battery_control.yaml` | ready-template compares cut-offs `== 100` and `== 15` only; kW entities are availability, not value equality |
| `PvOpti/src/energy_optimizer/config.py` defaults | `8.8` / `9.6` / `100` / `15` on the local-restore Settings |
| Fake watchdog comments / tests that assume those literals | same numbers |

Application defaults for local restore should become unset/required when
`mode=control`, same as site import/export limits — not HpeNas numbers in
generic Settings. Inventory always supplies them for live deploys.

**Implementation sketch**

1. Switch the two HA files to Jinja templates (`.j2`) in AnsibleNasConfigs, or
   template them in `roles/homeassistant/tasks/main.yml` from
   `energy_optimizer_battery_control_local_*` when that role copies
   `inventory_dir/homeassistant/automations/` and `templates/`.
2. Keep the **deployed** YAML on the HA host fully concrete (numbers in the
   rendered file) so fallback works if PvOpti is stopped. Do not leave
   `{{ }}` in `/config` unless HA itself is the renderer — it is not.
3. Point `tests/test_pvopti_watchdog_contract.py` at the rendered output, or
   render in the test from the same inventory values. Assert the OFF-only
   contract on the rendered text. Keep the existing assertion that ready does
   **not** require Remote EMS off.
4. Template the ready-template **cut-off** compares (`100` / `15`) from the
   same inventory variables. Leave charge/discharge **kW** out of ready.
   Ingest unlatch already requires 8.8/9.6 because that path runs after
   fallback restore, with Remote EMS off. Ready is a live gate during
   authorized commands: `apply_grid_charge` / `apply_export` write bounded
   command limits in place of the local 8.8/9.6 kW values, so a ready check
   of `== 8.8` / `== 9.6` would go false on the first verified command and
   stall Remote EMS. Availability of the kW number entities may stay; value
   equality to local restore must not.
5. Update `FakeHaWatchdog.run_fallback` (if B2 has not deleted it) to keep
   using Settings restore fields, never literals.

**Do not** in this step

- Add local-restore kW compares to `watchdog_ready`, even if ingest unlatch
  already has them. Ready staying true during Remote EMS is a tested
  contract, not a gap.
- Merge `battery_max_charge_kw` with local restore if a future clamp below
  rating is still a real policy. On HpeNas they are equal; the role already
  enforces restore ≤ rating.
- Template entity **IDs** unless they are already inventory-driven. Entity IDs
  staying as Sigen defaults is fine.

**Exit**

- Grep of AnsibleNasConfigs HA YAML sources shows no bare `8.8`, `9.6` in the
  PvOpti watchdog files; only `{{ energy_optimizer_battery_control_local_* }}`.
- Rendered host files contain the HpeNas numbers.
- PvOpti control-mode start without local restore env fails closed.
- Watchdog still never enables Remote EMS.

**Deploy:** homeassistant (templated YAML) then energy_optimizer if env
validation tightened. Confirm watchdog_healthy and a manual inspection of
rendered restore numbers on the HA host.

---

## Step D — delete leftover ceremony

Independent of A–C. Several small commits; each one green on the local gate.

### D1 — supervised re-entry remnants

**Status: implemented.** `BaselineSample`, `BaselineReport`, and
`evaluate_reentry_baseline` are gone. `safety.evaluate` / `SafetyInputs` /
`control_authorized` remain.

Capability Cleanup A.

- Confirm no production caller of `evaluate_reentry_baseline`,
  `BaselineSample`, `BaselineReport` (review already: tests + capability plan
  only).
- Delete those types and `tests/test_safety_and_forecast.py` cases that only
  exercise them.
- Keep `safety.evaluate` / `SafetyInputs` / `control_authorized` blockers that
  the battery loop actually uses. Do not merge Cleanup B (dual authorization)
  into this step.

### D2 — mode option strings are constants

**Status: implemented.** Standby and Command Charging (Grid First) are
`SIGENERGY_MODE_*` constants. Settings keep only the export command-mode
policy fields.

- Keep module-level `SIGENERGY_MODE_*` in `config.py`.
- Delete Settings fields that only store those strings:
  `battery_control_mode_standby`, `battery_control_mode_charge_grid_first`,
  `battery_control_command_mode`, `battery_control_fallback_mode`.
- **Keep as real runtime policy** (they choose among characterized modes):
  `battery_control_export_command_mode`,
  `battery_control_export_pv_command_mode`,
  `battery_control_export_pv_threshold_kw`.
- Call sites in `sigenergy_control.py` / `service.py` use the constants.
- Drop the corresponding validators and `tests/test_config.py` parametrized
  mode-string cases.

### D3 — SoC floors on this site

HpeNas deploys `battery_soc_min_pct` and `battery_control_min_soc_pct` both at
15%, with validators forcing control min ≥ reserve. That is one operating
reserve copied twice.

- Write discharge cut-off from `battery_soc_min_pct` (the operating reserve).
- Delete `battery_control_min_soc_pct` if no remaining caller needs a distinct
  control floor.
- Keep `battery_hard_soc_min_pct` (BMS usable-empty / EV-may-consume-reserve
  distinction in DESIGN.md).
- Keep `battery_control_local_discharge_cutoff_pct` as the **idle restore**
  value (Step C). It happens to equal the reserve on HpeNas; it is still a
  restore number, not a planner constraint.
- Inventory: drop `energy_optimizer_battery_control_min_soc_pct` if the
  setting dies.

### D4 — skip EV relay actuation when disabled

This step must not contradict the non-goal of preserving EV planning.
HpeNas is already observational / manual-relay
(`energy_optimizer_ev_control_enabled: false`; operators write
`switch.zewnatrz_garaz` in HA). Shadow planning with the relay off is
intentional and tested (`test_run_optimise_adds_shadow_vehicle_slots_while_relay_control_is_disabled`).
Dropping EV from the MILP, or stopping SoC / fault / connection collection,
would blank the Now view EV panel and remove vehicle load from the plan.

**Do**

- Keep `collect_ev_telemetry` on bootstrap, `run_optimise`, and the 1-minute
  cadence. Those updates feed the optimiser and `/api/status` (`ev`,
  `ev_control` reason, dashboard SoC / plugged / fault).
- Keep passing EV requirements into `optimiser_params` when telemetry is
  trustworthy. Do not pass `ev=None` solely because `ev_control_enabled` is
  false.
- Suppress only actuation: do not call `control_ev_charging` when the flag is
  false (it already returns immediately). Do not register a dedicated
  actuation job for a relay that will never close. If the current
  `ev_control` job is the 1-minute telemetry collector, keep that collection;
  drop only the `control_ev_charging` half, or split collection from control
  so collection still runs.
- Keep `ev.py` / `ev_control.py` and inventory entity IDs.

**Do not**

- Treat `ev_control_enabled` as an EV-planning switch. If a later change
  needs “plan without the vehicle”, introduce a separate flag; do not reuse
  the relay gate.
- Stop HA polls for EV entities on the 1-minute cadence.

**Exit**

- `evaluate_reentry_baseline` gone from `src/`.
- Grep finds no `EO_BATTERY_CONTROL_MODE_STANDBY` style settings.
- With `EO_EV_CONTROL_ENABLED=false`, no Shelly writes; EV telemetry and
  shadow vehicle slots still run; Now view still shows car SoC / connection
  / faults.
- Live battery semantics unchanged.

**Deploy:** energy_optimizer. EV remains disabled on HpeNas.

---

## Step E — thin controller labels, not the transaction

**Outcome:** operators and `/api/status` see one documented projection.
The ordered Remote-EMS transaction stays. Do not start by deleting names
the live row already holds.

There are two vocabularies today. Mixing them is the problem; pretending
the loop names are UI-only is inaccurate.

1. **Persisted controller row** (`ControllerStateRow.state` in `store.py`,
   default `DISARMED`). `battery_loop.py` writes `ENTERING_REMOTE`,
   `REMOTE_GRID_CHARGE` / `REMOTE_EXPORT`, `RESTORING_LOCAL`, `LOCAL_MSC`,
   and `RECOVERY_REQUIRED`. These are not dashboard aliases.
2. **`ControlResult.ControllerState`** (`DISARMED`, `PREFLIGHT`,
   `ARMED_IDLE`, `ACTIVE_CHARGE`, `ACTIVE_DISCHARGE`, `FALLBACK`,
   `LOCKOUT`). This is the transaction result enum. `PREFLIGHT` is almost
   only a transient `requested_state` on one unacknowledged-limit fallback
   path. `ARMED_IDLE` is “did not take an economic action” on that enum.

`/api/status` already prefers the persisted row when live gates are on
(`effective = state.state` after recovery / lockout / dry-run). The
frontend `CONTROL_BADGE` map matches those emitted strings; it is not a
superset of a smaller API. `ActionStatus` (`QUEUED` → `STARTING` →
`ACTIVE` → `RESTORING_LOCAL` → `RECOVERY_REQUIRED` / terminal) remains the
action lifecycle. Do not flatten `RECOVERY_REQUIRED` or drop
`RESTORING_LOCAL`; those are how interrupted writes resume to local
control.

**Do**

- Define `effective_state` as an explicit projection (named function or
  documented table) from `ActionStatus`, action kind (`GRID_CHARGE` /
  `EXPORT`), persisted `controller_state`, lockout, and recovery.
  Wire `/api/status` through that projection. Only then delete or rename
  labels.
- Keep emitting the live loop names (`ENTERING_REMOTE`, `REMOTE_*`,
  `RESTORING_LOCAL`, `LOCAL_MSC`) unless the projection replaces them with
  equally persisted equivalents in the same image as the SPA.
- After the projection exists, collapse `ControlResult` `PREFLIGHT` (and,
  if call sites are few, `ARMED_IDLE`) into the idle/disarmed side of that
  projection. Do not treat those enum members as the operator vocabulary.
- Normalize or migrate the singleton `controller_state` row
  (`store.py` `ControllerStateRow`, `schema_metadata`). Future schema
  changes need an explicit version transition; do not leave a live
  `current` row on a deleted string. On read, map unknown legacy values to
  the projection rather than showing a raw mismatch.
- After labels are consistent, only then consider whether
  `battery_loop.py` helpers can move next to `action_store` without
  behaviour change. No “module under 800 lines” quota; do not split files
  as a substitute for deleting states.

**Do not**

- Delete `ENTERING_REMOTE` / `REMOTE_GRID_CHARGE` / `REMOTE_EXPORT` /
  `RESTORING_LOCAL` / `LOCAL_MSC` on the grounds that they are
  dashboard-only. They are stored and already returned by the API.
- Weaken physical verification sample counts, Standby dwell, or lockout
  cooldown.
- Change `AckStatus` handling in this step. Number-entity ACK remains
  untrusted; physical verify remains authoritative. A later optional pass can
  stop branching on ACK variants that all lead to “wait for physical”.

**Tests**

- `tests/test_sigenergy_control.py` and `tests/test_battery_control_loop.py`
  update expected observed_state / persisted-state strings.
- API tests pin `effective_state` to the projection (including lockout and
  `RECOVERY_REQUIRED` precedence already in `web/routes.py`).
- Frontend build still typechecks; `CONTROL_BADGE` stays 1:1 with the
  projection, not with the `ControlResult` enum.

**Exit**

- `effective_state` is defined in one place; `/api/status` and the SPA
  consume that set.
- `ControllerState` has no `PREFLIGHT` (or it is unused and deleted).
- Live `controller_state.state` values are in the projection or migrated.
- Fault-injection tests still: verify success, verify failure → fallback,
  reversal through Standby, watchdog unhealthy → no economic write.

**Deploy:** energy_optimizer. If any persisted name changes, migrate the
singleton row in the same image as the API and UI.

---

## Suggested commit / deploy order

| Step | Repos | Live risk | Notes |
|---|---|---|---|
| A | PvOpti, ansible-nas, AnsibleNasConfigs | Low | Env keys removed; remaining flags already true on HpeNas |
| B1 | PvOpti | Low | Stale HA MQTT sensors need empty discovery once |
| B2 | PvOpti, ansible-nas, AnsibleNasConfigs | Medium | Watchdog liveness path changes; pair with a stop/start test |
| C | ansible-nas, AnsibleNasConfigs (PvOpti if defaults go empty) | Medium | Rendered YAML must be inspected on host; ready must not gain kW compares |
| D1–D4 | PvOpti, AnsibleNasConfigs inventory for D3 | Low | D4 keeps observational EV planning; only skip relay writes |
| E | PvOpti | Low–medium | Projection first, then optional enum collapse; migrate singleton state |

Do not start B2 until B1 has been live through at least one heartbeat-expiry
window observed as healthy. Do not start E until A and D2 are in, so tests are
not renaming flags and states at once.

## Local gate (every step)

```text
make test
make lint
make typecheck
make fe-build
```

Complete non-actuating suite when diagnostic tests matter:

```text
make build-dev
docker compose -f compose.dev.yml run --rm --no-deps \
  -v "$PWD/tools:/app/tools:ro" app pytest -q
```

AnsibleNasConfigs watchdog tests after B2/C:

```text
pytest -q tests/test_pvopti_watchdog_contract.py
```

Deploy with the existing ansible-nas skill/script, host `HpeNas`, tags
`energy_optimizer` and/or `homeassistant` as the step table says.

## Docs to update as steps land (not before)

- [`DESIGN.md`](./DESIGN.md) — module table, MQTT diagram, dual-flag
  paragraph, link this plan from the opening “current documents” list
- [`OPERATIONS.md`](./OPERATIONS.md) — going-live YAML block
- [`ROADMAP.md`](./ROADMAP.md) — current-state gates; do not keep Stage 0
  “no module over 800 lines” as an open success criterion
- `roles/energy_optimizer/docs/energy_optimizer.md`
- `.env.example`
- Mark capability-plan Stage 4 / Cleanup A / Cleanup F done when the matching
  step here is deployed; leave the rest of that document alone or archive it
  if it stays a reusable-product plan this repo is not executing

## Done when

- Live HpeNas still actuates bounded grid-charge and export under local MSC
  as the steady state.
- Direction permission is two flags, not four.
- HA is not showing Energy Optimizer recommendation sensors.
- Watchdog restore numbers in rendered HA YAML match PvOpti local-restore env
  and both come from HpeNas inventory.
- `evaluate_reentry_baseline` and duplicate mode-string Settings are gone.
- EV relay actuation is off while EV control is disabled; telemetry and
  shadow planning remain.
- `/api/status` `effective_state` is one projection; `PREFLIGHT` is not an
  operator label; persisted loop names are not treated as UI aliases.
- Physical verify, OFF-only watchdog, and fail-closed stale inputs remain.
