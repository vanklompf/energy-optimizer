# Reliability release — 14 October 2026

Deployed to **HpeNas** through the narrow ansible-nas `energy_optimizer` role.

## Committed fixes

- `4f29065` — weighted native-dispatch bounds for joint MILP search (KB R3).
  Matched retained workload median: **39.272 → 5.974 s**; fixed-EV recovery
  **3/3 → 0/3**, same inputs/solver and unchanged 60-second total budget.
- `72c1853` — heartbeat-only `misfire_grace_time=2` (KB R1 small-delay slice).
  Real APScheduler executor: **1.3 s late executes once**, **2.1 s late misses**.
  Existing 15-second cadence, 60-second expiry, single-instance coalescing and
  progress/lease/recovery eligibility remain in place.

## Verification and release tree

The complete gate ran in order: `make test` **815 passed**, `make lint` passed,
`make typecheck` passed (**39 files**), `make fe-build` passed. Focused
scheduler/MQTT regressions: **31 passed**.

The image was built from a clean detached worktree at **`72c1853`**, rather
than from the development worktree. Its frontend also passed `make fe-build`.
Release command, from `HomeLab/ansible-nas`:

```bash
ansible-playbook -i ../AnsibleNasConfigs/HpeNas/inventory nas.yml \
  --become --vault-password-file ../AnsibleNasConfigs/.vault_pass \
  --tags energy_optimizer --limit ansible-nas \
  -e energy_optimizer_source_directory=/tmp/opencode/pvopti-deploy
```

The source-directory override was invocation-local. Inventory was not edited.
Recap: **14 ok, 2 changed, 0 failed, 0 unreachable**. Health became available
after the normal startup-reconciliation retries.

## Runtime attribution and recovery

- Runtime image:
  `sha256:3a66172d5acc92239458314c403581d79d6410887cff2ecb1fdd688e0d458cf5`.
- Container started **11:41:42.960 UTC / 13:41:42.960 CEST**; healthy,
  **zero restarts** at the 11:43:36 UTC capture.
- Installed runtime **39 Python files** matched the clean release tree exactly:
  manifest SHA-256
  `8454d0ffcdd29fa1b8b2d354524cb6d6fc8e194f95c949c21cc56dced2becbbf`.
- Installed **7 frontend assets** matched the clean release build exactly:
  manifest SHA-256
  `11f32231556e450c89f85b719fb79c88e10167fe515485d5a9b7b2931996c7f9`.
- Manifest algorithm: sort files, join `relative_path:sha256(file_bytes)` with
  newline, SHA-256 the joined UTF-8 bytes; Python and frontend trees are separate.
- Read-only registration inspection of the installed scheduler confirms
  heartbeat **grace 2 s, cadence 15 s, expiry 60 s, coalesce true, max instances 1**.
  No second scheduler was started.
- Old-process shutdown physically verified local restore at **11:41:42.476 UTC**,
  RESTORE event `90413110-2709-41bf-a1c2-ceb56ab49afc`.
- Startup reconciliation physically verified local restore at **11:41:57.589 UTC**,
  RESTORE event `37dd472b-4539-4e80-b7e5-24c0023dba63`. Both records show
  Remote EMS off, verified configuration and three qualifying local samples.

## Ordinary planning and current state

Bootstrap run `86c2b700a24b4b52bf9fcebb7a1fc510`, started **11:41:57.623 UTC**,
completed **ok/optimal**, HiGHS **1.15.1**, **2,887.485 ms**, with **138 intervals**
and **31 EV candidates**. Readiness and economic stages were optimal, with
**joint scope**, zero reported gap and no fixed-EV recovery. This is a new
ordinary workload, not a matched replay of the historical timeout.

At **11:43:36 UTC / 13:43:36 CEST**: health `ok`, mode `control`, `LOCAL_MSC`,
no active action/current failure/lockout, lease held, watchdog healthy,
MQTT connected with latest heartbeat acknowledged, heartbeat age **8.52 s**,
and verified last fallback. EV relay automation remained disabled. Public
dashboard `https://pv.korta.top/` returned **HTTP 200**.

Recheck at **11:49:18 UTC / 13:49:18 CEST** retained healthy controller,
watchdog and acknowledged MQTT heartbeat (**6.16 s** old), with fresh site/EV
telemetry. Battery control, grid charging and export remained enabled.
The first ordinary quarter-hour run after deployment,
`9508ae30a1634432804201e1806b925b` at **11:45 UTC**, was **ok/optimal**,
**5,826.493 ms**, **137 intervals**, joint scope and no fixed-EV recovery.
No new exceptional diagnostic event was returned. This observes a planning
boundary but does not establish the long-term timeout or misfire rate.

No exceptional diagnostic event newer than the pre-release solver recovery
was returned at this capture. No artificial export/charge, scheduler delay,
broker outage or watchdog expiry was induced.

## Follow-up and revised maintenance priority

R3's formulation remedy and R1's small-dispatch-delay remedy are deployed;
observe ordinary planning boundaries rather than implement them again. A
sustained timeout-rate reduction and recurrence-free heartbeat behavior are
not established by this short capture. Historical successful publish/HA gaps
remain unknown; the larger R1 delivery/lag instrumentation proposal is deferred.

The active implementation order is now **R4, R5, R6, R7, R2, R8, R9**:
verification deadlines; long serialized transitions; HA/DNS/service
availability; active-monitor freshness evidence; durable EV OFF-ambiguity history;
Forecast.Solar resilience; review retention. Reopen the R1/R3 implementation
priority on attributed recurrence or new delivery/solver evidence.
