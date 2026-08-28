# Self-consumption as the default control mode

Status: **adopted current policy; transition details remain evidence-driven**

## Current policy

Use Sigen's local `Maximum Self Consumption` mode for most operation. Enable
Remote EMS only when PvOpti needs to perform an explicit action, such as forced
grid charging or deliberate export. Return control to local self-consumption
when the action finishes.

Sigen already balances household consumption, PV, and battery power well in
local self-consumption mode, including avoiding incidental grid import under
normal conditions. Delegating that continuous balancing to the inverter could
be simpler and more robust than reproducing it continuously in PvOpti.

## Candidate state model

```text
SELF_CONSUMPTION
  -> REMOTE_CHARGE
  -> REMOTE_EXPORT
  -> SELF_CONSUMPTION
```

Remote EMS actions are bounded by an explicit completion condition and timeout.
Cleanup disables Remote EMS so that Sigen resumes local `Maximum Self
Consumption` behavior. The controller and API call this state `LOCAL_MSC`.

## Potential benefits

- Sigen handles fast PV, load, and battery balancing locally.
- PvOpti only controls economically meaningful exceptions.
- The external controller needs fewer continuous set-point decisions.
- Communication or process failure can fall back to useful autonomous behavior.
- Incidental import caused by imperfect external balancing may be reduced.

## Caveats to verify

- Self-consumption does not guarantee zero grid import in every condition.
  Import may occur because of low SoC, reserve settings, battery or inverter
  power limits, transient load changes, or configured grid charging.
- Verify the latency and physical behavior of each transition into and out of
  Remote EMS.
- Verify whether mode transitions preserve or reset global ESS power limits,
  cut-off SoC values, reserve settings, and export controls.
- Confirm that disabling Remote EMS after every supported command reliably
  restores local self-consumption. Existing site evidence supports this, but
  the complete action lifecycle should be tested as one contract.
- Retain the independent OFF-only watchdog so controller failure disables
  Remote EMS.
- Avoid rapid mode switching by defining minimum action duration, hysteresis,
  and cooldown behavior where needed.
- Decide how planner intervals map to bounded actions when conditions change
  before an interval ends.

## Continuing research question

Would an exception-based controller, with local self-consumption as the steady
state and Remote EMS enabled only for explicit economic actions, preserve the
optimizer's useful outcomes while reducing controller complexity and accidental
grid flow?

Related authoritative evidence:
[`sigenergy-control-contract.md`](./sigenergy-control-contract.md). Current
design and operating policy remain in [`DESIGN.md`](./DESIGN.md) and
[`OPERATIONS.md`](./OPERATIONS.md); this note tracks remaining tuning questions,
not a competing policy.
