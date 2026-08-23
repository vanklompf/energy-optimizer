# Full-battery PV export without battery cycling

Status: research decision; no control change or deployment.

## Goal

When the stationary battery is already full (or at PvOpti's upper SoC target) and PV exceeds household/EV demand, export the surplus PV smoothly without intentionally charging or discharging the battery.

## What Sigen already does

Sigenergy documents **Maximum Self-Consumption** as:

1. PV supplies loads.
2. Remaining PV charges the battery.
3. Any surplus left after that is exported.
4. The battery supplies loads when PV is insufficient.

At a genuinely full battery, step 2 has no usable headroom, so this mode should already leave the battery approximately neutral and export the remaining PV. This is also proven on the installed system: with Remote EMS off, plant mode `Maximum Self Consumption`, and SoC 100%, the 2026-08-17 A baseline recorded battery power −0.001 kW, PV 2.212 kW, load 0.367 kW, and grid export 1.904 kW. The restored A state similarly exported 1.845 kW with battery power −0.02 kW.

Sigenergy separately defines **Charge Cut-Off SoC** as the capacity at which the
battery stops charging. Reaching that boundary therefore has a native meaning; it
does not require PvOpti to synthesize a zero-power charge command.

Therefore, **no mode switch is needed for the normal full-battery case unless measured history shows meaningful cycling rather than measurement noise or brief balancing behavior.**

## Modes that do not match the goal

### Fully Feed-in to Grid

Do not use this as a battery-neutral hold mode. Sigenergy documents it as maximizing inverter output and using battery discharge when PV alone is below that output. It can deliberately cycle/export the battery, which is the opposite of this requirement.

### Remote EMS Maximum Self-Consumption

The Modbus control surface exposes `Maximum self-consumption` as Remote EMS mode `0x02`, but it has the same self-consumption priority and does not create a documented "PV export before battery charging" policy. Entering Remote EMS only to select it adds ownership and failure risk without a demonstrated benefit.

### Custom / Solar Priority

Newer users report a mySigen Custom mode with a Solar Priority ordering that may
place grid export ahead of battery charging. Current official English documentation
and the published Remote EMS register contract do not define its exact behavior or
portable control mapping. Treat it as firmware/UI-specific functionality until it is
present and empirically characterized on this installation; do not infer or write an
undocumented mode value.

### Zero charge/discharge limits

Do not write zero to the global ESS limits. On this installation, writing a `0.0` limit physically disabled ordinary local battery operation even after Remote EMS was off. The configured local restores are 8.8 kW charge, 9.6 kW discharge, and 100/0% cut-offs.

## Existing battery-neutral capability

Remote EMS `Standby` (`0x01`) is empirically verified to remove intentional battery charge/discharge while PV remains available to the AC system. On this installation, neutral is a small residual band (±0.12 kW), not exactly zero.

Standby could support an optional **FULL_HOLD** behavior, but it should not be added merely because SoC reads 100%:

- local Maximum Self Consumption already produced the desired result at 100%;
- Remote EMS has no native timeout on Modbus-path loss;
- mode transitions add wear, transient behavior, fallback activity, and lockout exposure;
- ordinary cell balancing or SoC estimation can produce small power movement near full without representing economically meaningful cycling.

## Decision rule

Keep current behavior by default: an `IDLE` plan returns to local Maximum Self Consumption.

Consider a new `FULL_HOLD` intent only if recorded telemetry proves all of the following over multiple sunny periods:

- SoC is at/above the configured upper target;
- sustained PV surplus exists;
- battery charge/discharge repeatedly exceeds a material threshold rather than the ±0.12 kW neutral/noise band;
- the throughput is large enough to matter economically or for cycle life;
- the movement is not a short BMS balancing event;
- local Maximum Self Consumption exports less smoothly than a supervised Standby comparison.

Suggested observation metrics:

- time at/above upper SoC target;
- battery charge and discharge kWh while at that boundary;
- direction changes per hour;
- PV-surplus export kWh;
- 95th-percentile absolute battery power;
- duration above 0.12 kW and above a material threshold such as 0.3 kW;
- comparison against PV/load ramps and inverter/BMS alarms.

## If FULL_HOLD is later justified

Model it as a distinct typed intent, not as `IDLE`, `FALLBACK`, or a zero-power charge/discharge command.

Entry requirements:

- fresh SoC at/above a configurable entry threshold;
- fresh PV surplus above a configurable margin;
- no active charge/discharge/export command or EV/departure conflict;
- healthy lease and watchdog;
- explicit minimum dwell and limited transition rate.

Behavior:

1. Enter Remote EMS Standby using the existing verified transaction.
2. Verify battery power enters ±0.12 kW and PV surplus continues to grid.
3. Hold through short clouds/load spikes using hysteresis; do not chase second-to-second flow.
4. Exit to local Maximum Self Consumption when SoC falls below a lower threshold, sustained PV deficit appears, a higher-priority plan begins, or health/ownership changes.
5. On any mismatch, run the existing fallback and return Remote EMS off.

Initial conservative values for a shadow-only experiment could be:

- entry SoC: 99.5–100%;
- exit SoC: 98.5–99%;
- minimum surplus: 0.5 kW;
- entry confirmation: 5 minutes;
- minimum hold: 15 minutes;
- deficit confirmation before exit: 2–5 minutes;
- maximum transitions: 2 per hour.

These are design starting points, not live settings. A supervised A/B/A comparison must precede any unattended use.

## Sources

- Sigenergy, *SigenStor Home User Manual*: https://www.sigenergy.com/uploads/en_download/1735006360164536.pdf
- Sigenergy, current *mySigen App* manual: https://www.sigenergy.com/uploads/en_download/1748413421183055.pdf
- Sigenergy, *How to set operation mode on mySigen App*: https://www.sigenergy.com/au/support/files/658
- Sigenergy, *Charge/Discharge Cut-Off SoC Setting Description*: https://www.sigenergy.com/en/support/files/1243
- Sigenergy Modbus Protocol V2.7 (registers 30003, 40029, 40031–40048 and Appendix 6): https://www.sigenergy.com/uploads/us_download/1755488219226583.pdf
- Sigenergy Local Modbus discussion of firmware-specific Custom/Solar Priority behavior: https://github.com/TypQxQ/Sigenergy-Local-Modbus/discussions/300
- Local installed-system contract: [`sigenergy-control-contract.md`](./sigenergy-control-contract.md)
- Full-battery A/B/A evidence: [`commissioning/2026-08-17-attended-export-ess-first-0p5.md`](./commissioning/2026-08-17-attended-export-ess-first-0p5.md)
