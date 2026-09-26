# PV-first grid top-up Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task. Load the available safety-critical-code-review skill too; no live actuation or deployment is authorized by this proposal.

**Goal:** Preserve available PV while purchasing only economically justified supplemental energy, with a planner and controller that implement the same verified inverter behavior.

**Architecture:** Retain the existing economic `GRID_CHARGE` action, but give it an explicit, persisted charging strategy and a verified equipment contract. Prefer PV-first forced charging after field validation; otherwise use local MSC during potential PV production. Do not implement a new PCS-control path or add arbitrary Modbus writes.

**Tech Stack:** Python 3.14, PuLP/HiGHS, SQLAlchemy, Home Assistant Sigenergy integration, existing battery action loop/watchdog.

---

## Research conclusion and evidence boundaries

The manufacturer's Modbus Protocol V2.9 (2026-05-13), publicly mirrored in the integration repository, explicitly lists Sigen Hybrid TP2 models. Appendix 6 defines register 40031 mode 0x03 as `Command charging (consume grid power first)` and 0x04 as `Command charging (consume PV power first)`. Sections 5.2.1 and 5.2.4 distinguish global power limits from mode selection.[5]

The ESS charging limit at 40032 limits total ESS charging power, not exclusively grid charging. The PV, PCS-import and grid-point-import limits are separate, global controls. Restore explicit original/local settings after any temporary change; Remote EMS OFF does not reset these limits.[5]

The integration maintainer describes PV First as prioritizing solar and supplementing from the grid, but qualifies this by configuration and defers detailed behavior to Sigenergy documentation.[7]

A user reporting actual operation says PV First uses PV for the battery, tops up to its charging limit from the grid, and supplies household loads from the grid.[6] This differs from the maintainer's wording about PV surplus. Therefore, PV-first grid supplementation is well-supported as the leading solution, but household allocation, PV above the charging target, near-full behavior, and configured-grid-limit behavior must be measured on the installed TP2. The manual's mode enumeration alone is not a complete dispatch algorithm.

## Local evidence and scope

Read-only checkout inspected at commit `cf689640b5acd7d35a301c7d60abfd453f44bd64`; initially clean.

Earlier live audit on 2026-09-26:
- 12:52 local: Grid First; PV 0 kW; battery charging 6.318 kW; site import 8.407 kW; load 1.862 kW; SoC 48.6%.
- Automatic local-MSC return at 12:45:35: battery charging 2.949 kW with grid import 0.005 kW.
- This strongly supports mode-dependent suppression under the observed operating conditions. It does not prove Grid First suppresses all PV at every power target, firmware, or topology.

Confirmed source findings:
- `src/energy_optimizer/sigenergy_control.py:310-388`: charge path hardcodes Grid First.
- `src/energy_optimizer/service.py:219-225`: capability requirements hardcode Grid First.
- `src/energy_optimizer/battery_loop.py:596-603`: active charge monitor permits only Grid First.
- `src/energy_optimizer/battery_loop.py:682-835`: low grid import is currently a failure predicate, even if solar supplies charging.
- `src/energy_optimizer/mode_optimiser.py:197-210,471-482`: forecast PV contributes during GRID_CHARGE; planner behavior does not describe the observed PV suppression.
- `src/energy_optimizer/ev_optimisation.py:65-66` and `mode_optimiser.py:500-509`: surplus-PV gating also constrains charging and must be reviewed against the eventual field contract, not blindly removed.
- `src/energy_optimizer/capabilities.py:198-215`: headroom calculation credits measured PV alongside the AC bridge.
- `src/energy_optimizer/planning.py:165-223`: PV calibration uses completed telemetry hours without excluding curtailed/controlled hours. This creates a feedback risk; no claim is made that this already caused today's forecast error.

## Recommended policy

1. When native MSC can provide the desired charging, leave Remote EMS off.
2. When additional stored energy is economically justified and the PV-first contract has passed field validation, use `Command Charging (PV First)` with a bounded **total battery charging target**, not a grid-import target.
3. Use this validated strategy consistently, including no-PV periods once nighttime behavior has also been validated. Avoid daylight mode flipping and, especially, switching to Grid First merely because its own curtailment made measured PV zero.
4. Do not fall back to Grid First when PV First is unsupported or verification fails. Restore local MSC and expose a specific reason. Preserve lockout for unsafe or unverified restoration.
5. Do not add intentional PV suppression for negative-price arbitrage in this fix. That is a separate feature requiring an accurate opportunity-cost model and authorization.
6. Until PV First is validated, a conservative mitigation is to disallow Grid First when PV may be available, using forecast/daylight and recent uncurtailed evidence rather than the current zero-PV reading alone. This proposal does not enable that mitigation automatically.

## Task 1: Capture the physical contract with a separately authorized attended probe

**Objective:** Resolve the remaining dispatch uncertainty before enabling a new live strategy.

- Existing production controller must relinquish ownership through its supported disarm/restore workflow; verify local mode, watchdog, absence of unresolved latch, fresh readings and raw control readback where available. Never run competing writers.
- A: record local MSC, PV, household/EV load, battery power, SoC, grid import/export, all relevant limits and their timestamps.
- B: enter through the existing neutral sequence; select PV First at an operator-approved conservative total-charge limit. Begin with a modest bounded increment over native solar charging, not maximum charge.
- Verify simultaneous positive PV, bounded battery charging, reduced import relative to the PV-curtailed comparison, mode ownership and readback. Account for changing sun/load before comparing.
- Use separately bounded cases for PV below target, PV above target, changing household load and no-PV charging. If the approved envelope prohibits export, the PV-above-target case must not be attempted in a way that can export; defer it until a suitable explicitly approved test.
- Record whether excess PV serves the house, exports, or is curtailed, and whether limits are ceilings or tracked targets. Do not infer exact source allocation from one unsynchronized sample.
- A: restore explicit limits/cut-offs and Remote EMS off; verify local physical response. Abort on unstable or unexpectedly high battery power, stale readings, wrong direction, site-limit breach, unexpected export, ownership change or ambiguous restore. No automatic retries.
- Do not alter global PV/grid/PCS limits merely to make the experiment pass. Existing approved limits are preconditions, not test knobs.

**Acceptance:** timestamped A/B/A evidence supports a concrete strategy contract. A displayed option or successful service response is insufficient.

## Task 2: Make the charging strategy consistent end-to-end

**Files:** `src/energy_optimizer/config.py`, `service.py`, `sigenergy_control.py`, `battery_loop.py`, `action_domain.py`, `action_store.py`, `control_store.py`, and relevant API projections in `web/routes.py`.

1. Write failing tests in `tests/test_config.py`, `tests/test_capabilities.py`, `tests/test_sigenergy_control.py`, and `tests/test_battery_control_loop.py` for PV-first selection, missing capability, and exact mode monitoring.
2. Add one validated strategy setting/contract. Default new physical capability to unapproved until the attended gate is passed. Surface `pv_first_unverified` rather than silently using Grid First.
3. Persist the selected strategy with the action and audit evidence. Restart/recovery must not reinterpret an active action using a subsequently changed config. Reject unsupported/legacy in-flight strategy metadata through safe restore.
4. Use the same strategy in capability validation, command entry, initial physical verification and the active monitor. Do not simply allow either mode: a mode change outside the owned action remains a violation.
5. Preserve neutral entry, bounded limits, lease, watchdog, SoC/energy cutoffs, safe restore and persistent unverified-fallback lockout.
6. Run the targeted tests and review the complete actuator call sequence. No live control calls.

## Task 3: Align planner, replay and command limits with the measured contract

**Files:** `src/energy_optimizer/mode_optimiser.py`, `ev_optimisation.py`, `capabilities.py`, `replay.py`, and the command-intent translation path.

1. Add red regression fixtures in `tests/test_mode_optimiser.py`, `tests/test_capabilities.py`, `tests/test_replay.py`, and `tests/test_battery_control.py` for daytime mixed-source charging and the observed Grid-First mismatch.
2. Preserve total battery-side target semantics. Do not add PV twice to the charging request.
3. For a field-validated non-curtailing operating region, enforce aggregate balance: grid import minus export = house/EV load + charging input - utilized PV. Model battery-side energy and conversion losses consistently; separately calibrate PV-to-battery and grid-to-battery efficiency only if justified by evidence.
4. Bound battery power, signed AC-bridge power, site import and SoC independently. Recheck live limits at entry and during control; a forecast is not an instantaneous safety bound. Handle a sudden PV drop without exceeding site import.
5. Where field behavior diverts all PV to the battery or clips PV above a low charge target, explicitly model utilized PV/curtailment. Do not assume all forecast PV remains available to household load. Until that region is characterized, choose MSC there.
6. Keep optimizer, deterministic transition/replay and adapter contract consistent. Remove surplus-related restrictions only where field evidence supports the replacement constraints.
7. Replay representative sunny, cloudy, low-price, negative-price, high-EV-load and near-full cases against native MSC and the existing strategy. Preserve all original source telemetry; hypothetical savings remain modeled, not billed results.

## Task 4: Treat solar replacing grid as an economic transition, not an equipment fault

**Files:** `src/energy_optimizer/sigenergy_control.py`, `battery_loop.py`; tests in `tests/test_sigenergy_control.py` and `tests/test_battery_control_loop.py`.

1. Write failing tests where fresh PV rises and grid import falls below the economic-action threshold while charging stays safe.
2. After validated stable evidence, return to MSC with a reason such as `solar_now_sufficient`, rather than demanding additional import or raising a generic grid-flow fault. This is a controlled cancellation, not permission to ignore missing telemetry.
3. Also distinguish true battery-grid supplementation from household-only grid import. Positive site import alone does not prove that the remote command is still useful; compare measured/estimated dispatch with native MSC under the validated contract.
4. Keep wrong direction, unintended export, excessive battery power, upper site limits, stale/missing telemetry, cutoff breaches and ownership loss fail-closed.
5. Add hysteresis/dwell for ordinary economic transitions only. Never delay emergency restore or weaken the monitor to accept PV First.

## Task 5: Prevent curtailed output from corrupting solar availability estimates

**Files:** `src/energy_optimizer/planning.py`, `store.py` only if existing action history is insufficient; add `tests/test_pv_curtailment_calibration.py`.

1. Write a test with identical raw forecasts and uncurtailed history, plus an hour of control-induced zero PV. Assert the constrained hour cannot lower the calibration ratio.
2. Join calibration windows to control/limit/SoC evidence and exclude hours contaminated by known or suspected curtailment, including partial-hour transitions. Label excluded coverage and use the existing conservative fallback when clean evidence is insufficient.
3. Do not overwrite actual PV generation or billing telemetry with guessed available PV. If displaying lost PV, label it as an estimate with provenance.
4. Never use suppressed live PV alone to select a supposedly no-solar charging strategy.

## Task 6: Offline validation and release gate

From `/mnt/code/HomeLab/PvOpti`, using a compatible Python >=3.14 environment:

```bash
python -m pytest tests/test_config.py tests/test_capabilities.py tests/test_sigenergy_control.py tests/test_battery_control_loop.py tests/test_mode_optimiser.py tests/test_replay.py tests/test_battery_control.py tests/test_pv_curtailment_calibration.py -q
python -m pytest -q
python -m ruff check src tests
python -m mypy src/energy_optimizer
git diff --check
```

These are planned checks, not executed results. Require targeted RED/GREEN evidence, full applicable suite results, and independent safety review before committing the cohesive fix. Update deployment role wiring only if the new setting requires it; do not broaden or change unrelated safety configuration.

Release order: offline implementation/tests -> shadow/replay validation -> explicitly approved narrow deployment with new strategy inactive -> separately approved attended characterization -> authorize normal use only after acceptance. Existing unattended-control authorization does not automatically approve an untested command strategy.

**Success criteria:** PV remains harvested in the characterized operating region; site import reflects actual supplemental need; total battery target and global limits are respected; planner/replay match measurements within recorded tolerances; clouds and solar recovery do not produce unsafe import or mode flapping; fallback restores local behavior; constrained-PV hours cannot poison forecast calibration.

**Not done in this research:** no application-code edits, deployment, inverter writes, mode tests, or measured PV-first savings.

## Sources

[5] https://raw.githubusercontent.com/TypQxQ/Sigenergy-Local-Modbus/main/Modbus_reference_documentation/Sigenergy%20Modbus%20Protocol%20EN_V2.9.pdf
[6] https://community.home-assistant.io/t/sig-energy-system-integration/760448?page=7
[7] https://github.com/TypQxQ/Sigenergy-Local-Modbus/discussions/318
