# Native PV-surplus export

`PV_EXPORT` is a fourth planner mode alongside `LOCAL_MSC`, `GRID_CHARGE` and
`EXPORT`. It lets Sigen sell actual surplus PV instead of storing it, without
forcing a small battery discharge to satisfy a forecast grid-export threshold.

## Device policy

- Keep Remote EMS **OFF**, with dormant Standby and ordinary local MSC.
- Capture current battery SoC with fresh plant-power evidence on admission and
  round the ceiling down to
  **0.1%**, the resolution in Sigenergy Modbus Protocol V2.7 register **40047**
  (range 0–100%). Preserve the configured local discharge reserve and power limits.
- Freeze that ceiling for the action. The inverter supplies house demand first,
  then exports surplus; no fixed battery or meter power is commanded.
- A cloud/load deficit may cause native battery discharge to the house. If SoC
  drops below the ceiling, subsequent PV may refill that gap before exporting.
  This is not a battery-hold policy. Each new 15-minute action captures current SoC,
  including adjacent PV-export actions; it does not continually chase SoC or PV.
- Excess beyond site/inverter export capability may be clipped, rather than
  stored above the ceiling. The planner includes this cost of the policy.

The protocol names a writable ESS charge cutoff. Community reports for the same
HA integration describe its use in local self-consumption. Enforcement and
hysteresis on the installed firmware remain production observations, not assumed
commissioning results. References:

- [Sigenergy Modbus Protocol V2.7](https://kb.shelly.cloud/__attachments/a_aaad646499f81e63acf643d773ed6a4d950337cb03832f4f8e216fe645487d64/Sigenergy_Modbus_Protocol_V2.7.pdf)
- [Integration discussion #300](https://github.com/TypQxQ/Sigenergy-Local-Modbus/discussions/300)

## Planning and execution

The optimiser chooses this mode only with a real positive sell price and forecast
surplus after house/EV load. It compares immediate revenue with storing energy for
later, including terminal energy value and the existing per-session activation cost.
Forecast battery charge/discharge and commanded battery energy are zero in this
mode. Ordinary battery export remains a separate decision with its existing limits.
The existing export enable flag covers both export policies; dry-run stays inert.

Entry verifies the actual charge cutoff, local mode and three distinct fresh
post-write plant-power reports. Unchanged SoC, settings and zero power may retain
old HA timestamps while the integration remains live; nonzero power readings
must remain fresh and a wholly frozen feed fails verification.
Admission, lease, expiry, watchdog and restoration use
the same durable action lifecycle as other actions. Entry failures restore the
commissioned values. Monitoring accepts low/zero export and load-serving discharge;
there is no 0.5-kW economic cancellation or zero-energy completion for this policy.
Charging above 120 W triggers restoration only when displayed SoC exceeds the
frozen ceiling by more than **0.2 percentage points**. Charging at the displayed
ceiling, inferred battery-to-grid export and lack of surplus produce warning
evidence, not cancellation or cooldown: the current action continues. This is
economic validation, not proof of battery/grid source attribution. Invalid/stale
telemetry, reserve drift, mode/cutoff changes and hard site-limit violations still
trigger restoration. The separate 0.05-point cutoff-readback tolerance is unchanged.
Restoration requires the actual normal charge ceiling in a new HA read alongside
verified fresh local power reports, even when the battery is idle. Unchanged
setting timestamps are not poll timestamps. A stuck ceiling remains in automatic
recovery instead of being accepted from local power behavior alone.

On expiry, plan change at the next boundary, shutdown or restart, normal restoration
returns the configured ceiling (100% on HpeNas). The HA watchdog also restores
modified limits on heartbeat loss/emergency **with Remote EMS already OFF**. Its
readiness sensor permits a reduced local ceiling while heartbeat ownership is
fresh. Deploy that watchdog change before deploying the application.

## Production evidence

`/api/control/events?action_id=...` retains `pv_export_ceiling_selected`, entry
`pv_export_observation` and MONITOR snapshots: requested/observed cutoff, source
timestamps, SoC, PV, load, signed battery power and both grid directions. Behavior
is labelled `surplus_export_observed`, `serving_house_load`, `recharging_to_ceiling`
or `no_surplus`. Unsupported cutoff enforcement produces the explicit reason
`pv_export_charge_ceiling_not_enforced` followed by the normal restore/backoff.

The action's zero requested power/target energy means **no battery-power command**,
not a zero-valued inverter power-limit write. Meter energy is not attributed to
the battery; billing still comes exclusively from settled Pstryk data.

Production inspection on 31 October found HA's charge-cutoff timestamp still at
27 October despite current readback being correct; an unchanged SoC also had an
old timestamp while power reports continued. Independent function-03 reads using
`tools/sigen_raw_diagnostic.py` at **13:27:07 UTC** confirmed Remote EMS OFF,
Standby, 8.8/9.6 kW and 100/10% cutoffs. Native-policy verification therefore uses
distinct plant-power reports for liveness, including when battery power is pinned
at zero, while checking the actual cutoff value separately. A stale nonzero power
reading, wholly frozen feed, future timestamp or wrong cutoff still rejects the
policy. This inspection verifies the restored baseline, not firmware enforcement
of a lowered charge ceiling.

### Release checks — 31 October 2026

- Full non-actuating application suite: **987 passed**. The 24 PV-export cases
  cover economics, replay/clipping, native observations, disabled controls,
  unsupported enforcement, stuck-ceiling recovery, adjacent actions and shutdown.
- `make lint`, `make typecheck` (40 source files), `make fe-build` and
  `git diff --check` passed. The frontend build reports the existing two
  dependency advisories and large-chunk warning; dependency files were not changed.
- Fifteen isolated watchdog/local-HA/role configuration cases passed. HpeNas
  playbook syntax, targeted Home Assistant role lint and YAML lint passed.
- The watchdog/readiness update was installed first via ansible-nas, tag
  `homeassistant_pvopti_restore`, limit `ansible-nas`: **8 ok, 4 changed, 0 failed**.
  HA automation/template reload succeeded at **13:17:40 UTC**; readiness was ON
  and the fallback latch OFF. Both installed files match their rendered sources.

### Verified deployment

The final build, including unchanged-value timestamp handling, was deployed via
ansible-nas/HpeNas, tag `energy_optimizer`, limit `ansible-nas`, on
**31 October 2026**. Recap: **13 ok, 2 changed, 0 failed, 0 unreachable**.
The current source checkout also includes transition-reliability follow-ups 6–9.

- Runtime image:
  `sha256:c7d35d1358a1603654d4b94f7023e6711e2192f4db33d5999fc06eee67542719`.
  Started **13:33:27.992 UTC / 14:33:27.992 CET**, healthy, zero restarts.
- All **40 installed Python files** and **7 frontend assets** match the validated
  source/build. Python manifest SHA-256:
  `cb087a11f59fd13c7131412edd348630471725a797818fb3568534d6143d3146`;
  frontend manifest SHA-256:
  `43199913e225d207fbb1d112251f7513d23642c1998a615fae1631e55d32ecad`.
  Source remains uncommitted; these hashes identify the release.
- Startup recovery event `fb0d7d7e-d5d4-4a0a-b005-0121d0e6f5d1` verified
  OFF-first local restoration at **13:33:42.646 UTC**. At **13:34:02 UTC**:
  `LOCAL_MSC`, no current failure/lockout, lease held, watchdog healthy, MQTT
  connected and heartbeat 4.73 s old. Battery, grid-charge and export controls
  remain enabled in `control` mode. HA reports Remote EMS OFF, Standby and 100/10%
  cutoffs. Local and public health endpoints and the public SPA return HTTP 200.
- The legacy cached forecast initially lacked full night coverage. Its ordinary
  **13:30 UTC** refresh supplied 48 hours of coverage and restored `ok` planning.
  The final image's startup plan is **ok/optimal**, solve **1.66 s**.
- **No `PV_EXPORT` action has yet occurred**; the current plan selects local MSC
  and deliberate battery export. Installed source, startup recovery and the normal
  register baseline are verified. Actual lowered-ceiling firmware enforcement
  remains to be observed in the persisted entry/monitor/restoration evidence.
