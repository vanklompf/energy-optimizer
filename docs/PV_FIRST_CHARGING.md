# PV-first charging rollout

`GRID_CHARGE` describes an economic action. Its battery-power request is the **total battery charging power**, not an extra amount to add on top of PV.

## Simplified production policy — 26 November 2026

The operator requested removing the special mixed-source precaution and observing
normal PV-first behavior in production. The PV-only limit setting, planner/replay
cap, extra live clamp, cancellation rule, environment mapping and API field have
been removed. There is **no 4.5 kW PV-present or global ceiling on HpeNas**.

The ordinary discovered battery rating (8.8 kW), configured AC converter cap
(6.6 kW) and independent site-import headroom (14 kW minus load) remain. Commanded
charging still reserves converter/site headroom for complete loss of solar, so its
usual maximum is **6.261 kW battery-side**, whether PV is present or absent. This
change does not exploit extra DC charging capacity beyond that existing clamp.
The target is total battery charging, not additional grid charging. Expected
PV-first behavior is less grid input as PV rises, not PV + a fixed grid target.

Ownership, freshness, direction, power/SoC bounds, source consistency, zero-PV
authorization, OFF-only watchdog and verified restoration are unchanged. When
solar alone can cover the target, the existing return to native MSC remains;
no uncharacterized excess-PV routing is required. The earlier `pv_charge_limit_changed`
policy exit is gone. Publicly expected source replacement remains an assumption
to check against actual production evidence, not a claim of completed validation.

### Durable observation and review

- Before each PV-first charge attempt, a best-effort `DIAGNOSTIC` event with
  `phase=pv_first_charge_context` freezes the source-run identifier, requested
  target, efficiency assumption and effective battery/converter/site limits.
  It also copies that run's current-hour `pv`, `pv_raw` and `load` energy forecasts
  with confidence, plus at most five preceding collector samples from the last
  five minutes. Remote/native mode and stale flags are preserved, not inferred.
  Missing references stay missing. This event survives forecast/run expiry.
- Existing roughly 30-second active MONITOR samples retain requested/measured
  battery power, PV, house load, import/export, SoC, command mode, displayed
  limits/cutoffs and entity-native timestamps. PV-first charge snapshots now add
  `pv_first_charge` version 1: modeled charge input, modeled grid flow with/without
  PV, measured net grid, modeled residual, battery tracking error and whether PV
  exceeds the requested charging input. Rejections include the same evidence.
- Entry/readmission/handoff/restore events provide response and cleanup evidence;
  normal minute telemetry remains retained. No poller, faster cadence, extra
  inverter reads, schema migration or automatic test actuation was added.
  Context/snapshot diagnostic failures cannot authorize or block control.

For a days/weeks review, paginate `/api/control/events?limit=200` using
`before=next_cursor` until the whole Warsaw-time window is covered. Group by
action ID and follow HANDOFF predecessor/successor links. Freeze context first;
do not depend on forecasts (14-day retention) or runs (30-day retention) remaining.
Battery action/control-event and actual telemetry history are not routinely purged.

Compare distinct, fresh source reports at a stable requested target and similar
SoC/limits. Rising PV with roughly stable battery charging and falling **net** grid
import supports source replacement. Account for changes in household load, target,
battery response, source timing and modeled losses before attributing the change
to solar. Inspect entry versus preceding native telemetry and verified restoration
versus subsequent native telemetry for PV suppression/recovery; hourly forecasts
provide context, not an irradiance measurement. Separate failures, taper and
backoff from ordinary economic exits. Record coverage gaps and recovery separately.

These are aggregate, partly model-based observations, **not exact per-source battery
energy, verified curtailed-PV quantities, sub-second spike coverage or billed savings**.
Exact available sunlight cannot be reconstructed from generated PV alone. Independent
irradiance/reference generation or a separately requested controlled comparison is
needed if observations remain ambiguous. No settings should be changed just to
manufacture validation data.

### Deployment verification

Applied only the HpeNas `energy_optimizer` role on **26 November 2026**, recap
16 ok / 2 changed / 0 failed. At **15:48:18 CET**, the API confirmed PV-first
with both source authorizations, no special PV-limit field and no global charge
ceiling, discovered 8.8 kW charge rating, unchanged 6.6 kW converter / 14 kW site
import / 5.5 kW site export limits, successful replanning, healthy watchdog, no
current failure and no lockout. Runtime image:
`sha256:89a65adc8b4aa4dc3308d43e710ee622c36a13b9e6856a70e9c8ac18e8b6c850`.
An installed-code pure calculation returned the same 6.261 kW charge ceiling
for PV inputs 0, 1 and 3 kW at 0.3 kW household demand. Both new diagnostic helpers
are installed; no natural post-release PV-first charge attempt was observed during
this check, so production log emission/physical source replacement remain to review.

Validation: 1,088 non-actuating tests and 265 targeted charge/diagnostic tests passed;
lint, typecheck (42 source files), frontend build, eight non-Docker role tests,
Ansible syntax/lint and role YAML lint passed. Frontend build retains its existing
two high-severity dependency advisories and chunk-size warning. No forced charge,
HA/watchdog deployment, database migration, commit or push was performed.

## PV-only precaution — 26 November 2026 (superseded)

The operator requested restoring the previous zero-PV charging maximum while
retaining extra headroom during mixed-source charging. That deployment configured
`EO_BATTERY_CONTROL_PV_CHARGE_LIMIT_KW=4.5` instead of a global
`EO_BATTERY_MAX_CHARGE_KW=4.5` ceiling:

- Forecast/measured PV **>0.01 kW**: total commanded charging is at most 4.5 kW.
- Zero/negligible PV **<=0.01 kW**: discovered 8.8 kW battery rating and unchanged
  6.6 kW converter cap allow approximately **6.261 kW battery-side**, as before.
- Household demand can further reduce either command through the unchanged site
  import clamp. The 14 kW site import limit is not a battery-charge target.
- This precaution does not restrict native MSC, change restoration limits or
  alter export. PV-first remains the charge mode even at night.

The same conditional ceiling applies to planner/replay, live admission and the
final fresh-telemetry command clamp. If PV appears during an existing higher-rate
action, physical verification/monitoring rejects the outdated rate. An active
monitor records `pv_charge_limit_changed` and performs a controlled local restore
without a hardware-fault cooldown. One action per aligned slot prevents immediate
re-entry; a later planned slot can charge at the lower rate. Real physical faults
retain priority. This is monitored control, not a claim of sub-second clamping.

`/api/status` exposes `battery_control.pv_charge_limit_kw`, site-configuration history
records the policy, and ordinary/rejected MONITOR snapshots include it. The generic
default is unset, so other installations keep their existing limits.

Deployed via the HpeNas `energy_optimizer` role on **26 November 2026**, recap
16 ok / 2 changed / 0 failed. At **13:46:41 CET**, API status confirmed the
PV-only ceiling 4.5 kW, no configured global ceiling, discovered charge rating
8.8 kW, unchanged converter/site/export limits, successful startup replanning,
healthy watchdog, no current failure and no lockout. Runtime image:
`sha256:bacce5a53a090fa235cb862e7f03899adfe03726c0d3dfa8fc542c77683861da`.
An installed-code pure calculation (no inverter I/O) returned 6.261 kW for zero PV
and 4.5 kW for 1 kW PV at 0.3 kW house demand. This verifies configuration and
clamp installation, not natural dawn/mixed-source physical efficacy.

Validation: 1,083 non-actuating tests passed, plus lint, typecheck (42 source files),
frontend build, eight non-Docker role tests, Ansible syntax/lint and role YAML lint.
The first full run caught an unintended extra charge-policy diagnostic key on
export snapshots; logging was scoped to charging and the full suite rerun green.
Frontend build retains the existing two high-severity advisories and chunk-size
warning. No HA/watchdog changes, forced charge, commit or push were performed.

## Initial HpeNas bounded rollout — 25 November 2026 (historical)

The operator requested enabling combined PV + grid charging based on public
documentation, with generous headroom. The rollout configuration selects
`pv_first` and authorizes both positive-PV and zero-PV operation using the existing
verification flags. **This authorization is not a claim that field characterization
has already passed.** First-action physical results and restoration must be recorded
separately; existing entry/monitor verification and automatic recovery remain active.

The initial rollout capped total commanded battery charging at **4.5 kW** through
`EO_BATTERY_MAX_CHARGE_KW`. This is PV + grid combined, not an additional grid
allowance. With `eta_charge=sqrt(0.90)`, full loss of PV needs at most **4.744 kW**
AC: 1.256 kW below the 6.0 kW nominal converter power and 1.856 kW below the
configured 6.6 kW limit. Household demand independently reduces the 14 kW site
import headroom. Native MSC/watchdog restoration stays at its commissioned 8.8 kW
battery charge limit. Export settings are unchanged.

### Public evidence and remaining uncertainty

- [Sigenergy Modbus V2.9, 13 May 2026](https://raw.githubusercontent.com/TypQxQ/Sigenergy-Local-Modbus/main/Modbus_reference_documentation/Sigenergy%20Modbus%20Protocol%20EN_V2.9.pdf),
  section 5.2.1 and Appendix 6: mode `0x04` is command charging consuming PV
  first. `40032` limits total ESS charging, separately from PV (`40036`),
  PCS/converter import (`40044`) and grid-point import (`40040`). The power-flow
  diagram distinguishes DC PV/battery branches from the AC converter interface.
- [Manufacturer TP2 datasheet](https://www.sigenergy.com/uploads/en_download/1742440692263021.pdf):
  6.0 TP2 has 6 kW nominal AC output, 6.6 kVA maximum apparent output and
  12 kW maximum PV input. The 6.6 kVA output rating alone is not proof of an
  identical continuous AC charging rating; this rollout stays below nominal.
- [Integration maintainer explanation, 19 April 2026](https://github.com/TypQxQ/Sigenergy-Local-Modbus/discussions/318):
  PV-first prioritizes solar and supplements from grid; zero-PV behavior should
  match grid-first. The maintainer explicitly qualifies configuration dependence.

Expected behavior is one total battery-charge ceiling with PV supplying part and
grid supplying the remainder. PV-to-battery DC power need not traverse the AC
bridge, but both sources share the battery charge path. This rollout deliberately
does not exploit extra DC headroom. Public documentation does not establish this
unit's precise household allocation, taper, excess-PV behavior or response timing.
The existing supported region requires PV below the total charging input; outside
it, native MSC remains available rather than relying on uncharacterized routing.

### Deployment verification

Applied only the HpeNas `energy_optimizer` role on 25 November at approximately
15:03 CET, reusing the existing `energy-optimizer:local` image
(`sha256:e08b5bf43f7e67e56f9ac1a434a9760ec419f3e3bd9f23d73912ea2eb023cc51`).
No application rebuild, HA deployment, manual inverter commands, lease bypass or
forced charging probe was performed. The normal restart completed the previous
export action with reason `shutdown`; the current slot is not forcibly re-entered.

At **15:04:48 CET**, the read-only API confirmed `pv_first`, both authorization
flags, effective battery charge ceiling 4.5 kW, unchanged 6.6 kW AC / 14 kW site
import / 5.5 kW site export limits, healthy watchdog, no current failure and no
lockout. Startup replanning completed optimally. The next planned grid-charge
interval was 26 November 03:45 CET; no mixed-source physical validation was
available at deployment time (reported PV was zero). These are configuration and
planning results, **not proof of PV-first charging efficacy**.

Checks: complete pre-change-test suite 1,060 passed; targeted charging/control suite
including nine new ceiling cases 236 passed; lint, typecheck and frontend build
passed. Frontend build retained two high-severity dependency advisories and the
large-chunk warning. Seven non-Docker role tests, Ansible syntax check, targeted
Ansible lint and role YAML lint passed. Role pytest required disabling automatic
plugin loading because the installed legacy Molecule plugin imports removed
Python `pipes`; no Molecule/privileged integration test was run.

## Previous deployment posture

- `EO_BATTERY_CONTROL_CHARGE_STRATEGY=legacy_grid_first`
- `EO_BATTERY_CONTROL_PV_FIRST_VERIFIED=false`
- `EO_BATTERY_CONTROL_PV_FIRST_NIGHT_VERIFIED=false`

The legacy strategy is blocked whenever solar may be available, independently of measured PV. Its conservative geographic daylight envelope includes twilight and uses the longest day at the site: some winter morning/evening grid-charge opportunities are deliberately sacrificed. Outside this envelope, nonzero forecast or measured PV also blocks legacy charging. Local self-consumption remains available. Existing export and EV permissions are unchanged.

The read-only `/api/status` battery-control section exposes the strategy and both verification flags. Missing or changed strategy metadata on an active legacy action requires local restoration, not silent reinterpretation.

## Scope of the existing PV-first implementation

Setting `charge_strategy=pv_first` alone does not authorize it. The day verification flag gates the new physical behavior; the night flag additionally gates operation with zero measured PV, including zero-PV daytime conditions. Only the PV-below-charge-target region is modeled. Excess-PV/low-target conditions return to local self-consumption until separately characterized.

Command limits reserve enough site and AC headroom for complete loss of PV. This is deliberately more conservative than exploiting every available DC-coupled charging opportunity. A future independently verified import clamp may justify relaxing it, but is not assumed here.

Fresh, consistent evidence that solar now suffices triggers a controlled return to local self-consumption. Economic cancellation cannot bypass wrong-direction, excessive-power, site-limit, ownership, freshness, watchdog or restoration checks. A durable action per interval prevents immediate re-entry after cancellation.

## Calibration

PV calibration excludes hours overlapping controlled entry/restoration, unresolved control, command/Standby telemetry and near-full batteries. Diagnostics report clean/excluded coverage; insufficient clean evidence keeps the existing neutral correction factor. Recorded generation and settled Pstryk meter data are never replaced with estimated available solar.

## Enablement checklist

Run a separately authorized attended local → bounded PV First → local probe on the installed TP2. Verify fresh physical response, PV retention, bounded battery/grid power, relevant control readback, and explicit limit/cutoff restoration. Characterize PV below/above target, household allocation and zero-PV operation; do not toggle global PV/PCS/grid limits to force a pass. Abort on unstable or unexpectedly high battery power or ambiguous restoration. Deployment does not set either verification flag true.

Research and the implementation proposal are in `.hermes/plans/2026-09-26_130003-pv-first-grid-top-up.md`.
