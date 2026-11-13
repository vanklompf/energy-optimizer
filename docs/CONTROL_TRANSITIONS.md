# Battery transition reliability

Items 1–3 and the host-local HA connection from the 28 October reliability review
were **deployed to HpeNas on 28 October 2026, verified at 23:37 CET / 22:37 UTC**.
Source installation and startup
recovery are verified below; sustained transition efficacy and device-side causes
remain observation work. Direction gates, power/SoC limits, freshness, watchdog,
lease and automatic failure cooldown remain active.

**Follow-up items 6–9 were deployed on 31 October 2026** with the
[native PV-surplus-export release](PV_SURPLUS_EXPORT.md#verified-deployment).
The 28 October manifest and evidence below describe the earlier image.

## OFF-first restoration

1. Attempt and acknowledge Remote EMS OFF before reading the full configuration,
   selecting a mode, restoring rated limits or waiting for power to settle.
2. With remote authority relinquished, select dormant Standby and restore the four
   explicit local limit/cutoff values. Never derive originals from displayed zeros.
3. Verify Remote EMS OFF, local Maximum Self Consumption, fresh import evidence and
   three distinct good battery reports. Local self-consumption need not be neutral.

Unacknowledged OFF receives a separately bounded best-effort OFF, remains
unverified, and prevents mode/limit writes until a subsequent recovery attempt
acknowledges OFF. Exceptions and command cancellation cannot suppress the bounded
emergency OFF. Incomplete configuration or physical verification retries through
the existing recovery lifecycle. No ON operation is added to fallback/watchdog.

This removes the recovery wait in active Standby that exposed the 26 October
large-discharge trajectory and later opposite-direction settling. Standby-neutral
is still required for entering remote control and for a charge/discharge reversal.
No neutral band or existing verification deadline was widened.

## Planning at the slot boundary

An active, healthy action can wait for replacement planning for **at most ten
seconds beyond its original slot end**. The same actuator owner retains the lease,
checks watchdog/direction/capability authority and monitors physical constraints.
Each grace read is bounded by the remaining deadline. This is a fixed deadline,
not a new ten-second allowance per tick. No queued or failed action is extended.

The successor must still be adjacent, same direction, actual command mode and
cutoff, and pass normal live authorization. A local/failed/incompatible replacement,
lost authority, physical rejection or grace expiry restores locally. Old-slot
sampled energy ends at the original boundary; subsequent delivery is carried into
the successor's budget, including the verification period. It is not settlement.

## Consistent command response

Charge entry uses the same `charge_observation_reason` as monitoring, including
requested-power upper bound, opposite direction, source consistency and site
headroom. New setpoints must settle within the existing bounded verification
window. Three increasing post-write battery source reports are required for both
charge and export verification; repeated HTTP polls cannot multiply evidence.

Failure snapshots survive before early monitor returns. Failed command entry and
successful fallback are separate flags. A verified embedded fallback can complete
the failed action without another OFF/limit-write/local-verification transaction.
The original initiating reason and automatic cooldown are preserved.

## Follow-up reliability — items 6–9 (deployed 31 October)

- **6 — Small commands/economic exits:** shared 1-W downward quantization after
  clamps; a derived admission minimum 20 W above the monitoring deadband. A marginal
  battery deficit (at most 20 W, still positive) or meter-effect deficit (at most
  50 W) gets one extra distinct report, bounded to 60 s even if HA repeats a report.
  Healthy evidence resets persistence; any real fault bypasses grace. Persistent
  marginal loss, loss of useful meter effect with healthy battery response, and
  pre-write economic headroom loss cancel the slot without one-hour fault cooldown.
  They still restore locally and preserve one-action-per-slot. Failed restoration
  remains `RECOVERY_REQUIRED`; no device-side SoC/taper cause is assumed.
- **7 — Forecast resilience and economic relaxation:** quarter-hour-aligned
  transient retries, ordinary two-boundary refresh, durable 429 backoff. Validated
  cache aged 1–6 h can support an otherwise actionable plan only with full plane
  and planning-horizon coverage. `cached` confidence and a persisted warning identify
  the economic relaxation; age, coverage and next fetch/retry reason are exposed.
  Cache beyond six hours, missing forecasts and stale live telemetry do not qualify.
- **8 — Scheduler:** explicit two-second dispatch grace, coalescing and single
  instances for ordinary jobs; one-second-plus dispatch-delay evidence. Missed stale
  work is not queued for replay. Existing cadence, heartbeat and ownership remain.
- **9 — Capability recovery:** retry failed discovery from fresh ordinary telemetry
  collection, retain accepted cache through outages, clear only the current error
  on successful discovery. A genuine changed valid fingerprint stays blocking
  through invalid/unavailable reads; only valid matching evidence clears drift.

Regressions include `test_economic_effect.py`, `test_forecast_resilience.py`, and
the existing command, scheduler, observability and capability suites. All use fakes
or mock transports; no inverter or deployed service is contacted.

Validation for this follow-up: **963 tests passed** (65 more than the deployed
baseline), then `make lint`, `make typecheck` (**39 source files**) and
`make fe-build` passed. `git diff --check` is clean. The frontend retains its two
high-severity dependency advisories and large-chunk warning; no dependencies were
changed. Only PvOpti source/tests/docs changed in this round: no inventory, role,
database-schema, deployment, commit or push changes.

Separate accuracy follow-up: [Forecast.Solar documents period keys as end times](https://doc.forecast.solar/doku.php?id=api:estimate#content),
whereas the existing hourly mapper treats timestamps as interval starts. That
possible alignment mismatch is unchanged here and needs dedicated conversion and
calibration regressions. These cache/retry tests are not a forecast-accuracy claim.

## Non-actuating regression coverage

- `test_sigenergy_control.py`, `test_control_diagnostics.py`: OFF ordering,
  cancellation/exceptions, unavailable OFF, explicit restores, frozen reports,
  local recovery, diagnostic failure isolation and historical anomaly values.
- `test_command_response.py`: step-down settling, repeated versus distinct
  reports, pre-write/missing/future timestamps, opposite flow, hard limits and
  hanging-read deadline.
- `test_battery_continuation.py`: publication during grace, incompatible/failed
  replacement, absolute grace expiry, blocked reads, watchdog/hard-limit exits,
  energy partitioning, failed-entry evidence and single embedded recovery.

## Deployment and remaining observation

Validation: `make test` **898 passed**, then `make lint`, `make typecheck`
(39 source files) and `make fe-build` passed in order. Three isolated deployment
configuration tests and the Ansible sample-inventory syntax check passed; role
lint/YAML checks passed. HpeNas inventory-wide YAML lint still reports the same
pre-existing formatting errors as its committed baseline. The frontend build
reported two high-severity dependency advisories, without dependency changes.
A read-only `GET /api/` from the existing container to the host gateway returned
HA HTTP 200; it issued no refresh/control call and did not change the live URL.

### Verified deployment — 28 October 2026

Built and deployed through ansible-nas with HpeNas inventory, tag
`energy_optimizer`, limit `ansible-nas`. Preview selected one local host and only
the application role. Ansible recap: **14 ok, 2 changed, 0 failed, 0 unreachable**.
The application source remains uncommitted; manifests identify the installed code
rather than incorrectly attributing these changes to the checkout's base commit.

- Runtime image: `sha256:ef901ea819ba6926cacbd6b4f9104d67bfa0103553f0ad6250f95eb085c7cce9`.
  Container started **22:36:24.302 UTC / 23:36:24.302 CET**, healthy, zero restarts.
- All **39 installed Python files** match the pre-build validated source. Manifest
  SHA-256: `05972040de9fcbe65482e7a4a95a616f8255fb6064c558f271179ec7852ccceb`.
  **7 frontend assets**, manifest SHA-256:
  `aec462cfb6282c4d6ae287493ed94f62330c79ba3be5988dc7ddf0e4db421070`.
- Configured HA URL is now `http://host.docker.internal:8123`, resolving through
  Docker's static host-gateway mapping to `172.17.0.1`; authenticated HA `GET /api/`
  returns **HTTP 200**. The `homeassistant` bridge network is unchanged.
- Startup RESTORE `7e20df4a-ac59-4980-8f60-69a6ffcd3ec5`, attempt
  `17fd2370-3b39-4cef-b50c-1db363d203c7`, verified **22:36:38.650 UTC** in
  **12.655 s**. It records `restore_sequence=off_first`, OFF `IDEMPOTENT_NOOP`,
  no neutral phases, and source-report progression **0→1→2→3**. This verifies the
  already-local path, not an active remote-to-OFF transition.
- The old image's shutdown RESTORE `a3635768-89fd-4063-8f8e-2805b361849d`
  verified **22:36:23.746 UTC** in **47.289 s** using its legacy ordering. Do not
  credit that duration or sequence to the new recovery implementation.
- Bootstrap `e7fe073f9bf0435bbf9f6d328a02a377` is **ok/optimal**, solve
  **208.859 ms**, zero scheduled EV energy. Two Pstryk DNS retries recovered
  automatically; all provider failure counters are zero. These external-provider
  retries are separate from the now host-local HA path.
- At **22:37:39 UTC**, controller **LOCAL_MSC**, no active action/current failure
  or lockout, lease held, watchdog healthy, MQTT connected and heartbeat acknowledged
  (**0.385 s** old). Fresh battery/site observations, SoC **37.2%**. Live battery,
  grid-charge and export flags remain on; EV automation remains off. Public
  `https://pv.korta.top/healthz` and the SPA return **HTTP 200**.
- The shutdown-aborted **22:30–22:45 UTC** action remains terminal under the existing
  one-action-per-slot contract. The plan still schedules later grid charging;
  normal automatic admission can resume next slot. No manual command, second stack,
  threshold change, HA restart, commit or push was used for deployment verification.

Deploy only through ansible-nas/HpeNas when explicitly requested. Its HA connection
can use `http://host.docker.internal:8123` with `host.docker.internal: host-gateway`
in container host mappings. HA runs on the host; container `localhost` would point
back at PvOpti. MQTT/Traefik remain on the existing bridge network.

After deployment compare naturally occurring reset versus handoff decisions,
boundary latency, OFF latency, fresh power trajectories and recovery outcomes.
Independent read-only register/power correlation is still needed to explain the
underlying R12 device behavior and apparent physical SoC limits. These changes
contain and diagnose those cases; they do not prove their device-side cause or
financial impact. Do not introduce a second live stack or deliberate outage.
