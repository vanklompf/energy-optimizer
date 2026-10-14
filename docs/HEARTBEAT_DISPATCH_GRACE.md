# Heartbeat dispatch grace (14 October 2026)

Addresses the small-lateness slice of KB proposition **R1**. The
`battery_heartbeat` APScheduler job now explicitly uses
`misfire_grace_time=2`, replacing the inherited one-second default.

Recorded heartbeat dispatch misses were approximately 1.01–1.3 seconds late.
The two-second grace lets these invocations execute once, with the existing
lease/controller-progress/recovery eligibility checks and a freshly generated
payload. `coalesce=True`, `max_instances=1`, the 15-second cadence and
60-second heartbeat/watchdog expiry remain unchanged. Other jobs retain their
existing grace settings. This is scheduler dispatch tolerance, not a watchdog
timeout extension or a source of controller progress.

`tests/test_scheduler.py::test_heartbeat_dispatch_grace_uses_real_executor`
uses APScheduler's real coroutine executor with a deterministic clock:
1.3-second lateness executes once; 2.1-second lateness produces a missed event
without publication. Registration coverage checks cadence, serialization,
grace and expiry. Existing MQTT tests preserve suppression for stale progress,
lost lease and recovery, including reconnect behavior.

The larger R1 proposal (actual delivery-gap evidence, PUBACK/HA distinction and
event-loop blocker investigation) remains deferred. This change does not
establish the delay's cause or reconstruct historical successful delivery.
Verification on 14 October: **815 tests passed**, `make lint` passed,
`make typecheck` passed (39 source files), and `make fe-build` passed, in that
order. The focused scheduler/MQTT suite passed **31 tests**. Committed as
`72c1853` and deployed to HpeNas on 14 October. Installed registration confirms
the 2-second grace; runtime source manifests match the committed tree and
current watchdog/MQTT/controller status is healthy. See
[release evidence](2026-10-14_RELIABILITY_RELEASE.md). Ordinary recurrence
observation remains follow-up work.
