# Backup reserve and the 15% export boundary

The grid-connected reserve is `EO_BATTERY_SOC_MIN_PCT` (10% on HpeNas).
The native/off-grid discharge cutoff remains fixed at 0%; BMS protection is
independent. The Gateway's Backup SoC is a separate register (`40046`), not the
discharge cutoff (`40048`). Lowering only `40048` does not reconcile Backup SoC.

For a Gateway installation, enable the exact HA number entity and configure
`EO_BATTERY_CONTROL_BACKUP_SOC_ENTITY=number.sigen_plant_ess_backup_state_of_charge`.
PvOpti reconciles it to the operating reserve with Remote EMS OFF and requires
fresh actual readback. No extra reserve percentage or arming step is introduced.
Startup/restoration and entry correct drift; continuation and active monitoring
(including native PV-surplus export) reject unverified reserve state and use
ordinary OFF-first recovery/backoff.
Dry-run planning does not reconcile hardware. `/api/status` includes
`battery_control.reserve_policy`; diagnostic `backup_reserve_readback` events
retain expected/observed percentages, source time and rejection reason.

Active monitors timestamp observations after the HA batch read completes, rather
than reconstructing the time from an earlier control-cycle timestamp. Reserve
checks allow at most **50 ms of future-report clock skew**; the existing maximum
age for old reports is unchanged. Missing/invalid values, reserve mismatches and
reports further in the future still reject. Diagnostics retain the actual source
and observation timestamps without clamping either one. This tolerance is fixed,
not a new configuration setting, and does not relax power-response verification.

Export monitoring now distinguishes `export_command_response_lost` from
`export_absorbed_by_site_load`. When the meter effect disappears and battery
response is below half the command (the existing entry-response minimum), this
is a failed physical response, not economic household absorption. PV-first
physical saturation retains its separate handling. Snapshot evidence includes
command, load and observed reserve. No monitoring floor or safety limit is relaxed.

Command verification retains `last_sample_rejection`. A deadline during an
observation sleep preserves that rejection; only an outstanding physical read
gets `command_read_deadline_expired`. `deadline_phase` distinguishes the two.

HpeNas's independent OFF-only watchdog reacts to loss of confirmed `On Grid`
status, even with healthy heartbeats: restore Remote EMS OFF, dormant Standby,
normal power limits, 100% charge cutoff and 0% discharge cutoff. Readiness and
latch release require grid return; normal heartbeats then permit automatic
resumption. Backup SoC stays at 10%; the Gateway permits outage use below it.
This is not a claim of tested islanding or a substitute for the BMS.

Validation should cover raw function-03 readback of 40046/40048 and subsequent
natural discharge below the old 15% boundary. Do not infer physical efficacy
from successful startup alone or force a grid outage as part of deployment.
