# PV-first charging rollout

`GRID_CHARGE` describes an economic action. Its battery-power request is the **total battery charging power**, not an extra amount to add on top of PV.

## Deployment posture

- `EO_BATTERY_CONTROL_CHARGE_STRATEGY=legacy_grid_first`
- `EO_BATTERY_CONTROL_PV_FIRST_VERIFIED=false`
- `EO_BATTERY_CONTROL_PV_FIRST_NIGHT_VERIFIED=false`

The legacy strategy is blocked whenever solar may be available, independently of measured PV. Its conservative geographic daylight envelope includes twilight and uses the longest day at the site: some winter morning/evening grid-charge opportunities are deliberately sacrificed. Outside this envelope, nonzero forecast or measured PV also blocks legacy charging. Local self-consumption remains available. Existing export and EV permissions are unchanged.

The read-only `/api/status` battery-control section exposes the strategy and both verification flags. Missing or changed strategy metadata on an active legacy action requires local restoration, not silent reinterpretation.

## PV First is implemented, not field-validated

Setting `charge_strategy=pv_first` alone does not authorize it. The day verification flag gates the new physical behavior; the night flag additionally gates operation with zero measured PV, including zero-PV daytime conditions. Only the PV-below-charge-target region is modeled. Excess-PV/low-target conditions return to local self-consumption until separately characterized.

Command limits reserve enough site and AC headroom for complete loss of PV. This is deliberately more conservative than exploiting every available DC-coupled charging opportunity. A future independently verified import clamp may justify relaxing it, but is not assumed here.

Fresh, consistent evidence that solar now suffices triggers a controlled return to local self-consumption. Economic cancellation cannot bypass wrong-direction, excessive-power, site-limit, ownership, freshness, watchdog or restoration checks. A durable action per interval prevents immediate re-entry after cancellation.

## Calibration

PV calibration excludes hours overlapping controlled entry/restoration, unresolved control, command/Standby telemetry and near-full batteries. Diagnostics report clean/excluded coverage; insufficient clean evidence keeps the existing neutral correction factor. Recorded generation and settled Pstryk meter data are never replaced with estimated available solar.

## Enablement checklist

Run a separately authorized attended local → bounded PV First → local probe on the installed TP2. Verify fresh physical response, PV retention, bounded battery/grid power, relevant control readback, and explicit limit/cutoff restoration. Characterize PV below/above target, household allocation and zero-PV operation; do not toggle global PV/PCS/grid limits to force a pass. Abort on unstable or unexpectedly high battery power or ambiguous restoration. Deployment does not set either verification flag true.

Research and the implementation proposal are in `.hermes/plans/2026-09-26_130003-pv-first-grid-top-up.md`.
