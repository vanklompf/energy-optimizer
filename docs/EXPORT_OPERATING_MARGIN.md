# Export operating margin (2026-10-07)

Current-setting update (15 Oct UTC / 16 Oct CEST): the deployed effective
ceiling is **5.0 kW**, with **3% / 4.85 kW** operating target. The 4.0/3.88 kW
settings and samples below are the **7 October calibration regime**, retained
as dated evidence. See [the latest release record](2026-10-15_R4_R5_RELEASE.md).

HpeNas sets `EO_EXPORT_OPERATING_MARGIN_PCT=3.0`: the 4.0 kW hard meter
ceiling remains unchanged; the planning and battery-command operating target
is **3.88 kW**, reserving **120 W**. Generic image/role defaults remain 0%
(opt-in by site). The accepted range is finite `0 <= percent < 100`.

The effective capabilities API exposes `export_operating_margin_pct` and
`export_operating_limit_kw` separately from `grid_export_limit_kw`.
The configured percentage is also recorded in site-configuration history.
Both planner (including EV readiness solves) and live admission/final command
clamps use the operating target. Clamping takes the minimum of this target
and the intent's meter limit, **without applying the percentage twice**.
Battery-side conversion uses discharge efficiency; shared PV/inverter limits
remain independent. Intent physical verification and active monitoring retain
the hard ceiling, not the softer operating target. No monitoring deadband,
freshness, restoration, watchdog, lease, lockout, or control gate is relaxed.
This is an open-loop cushion, not continuous load-following or a hardware clamp.
Native self-consumption/PV cannot be forced to respect the softer target by this
setting; it bounds the planner model and PvOpti's exceptional battery command.

## Historical basis and limits

Read-only `/api/control/events?limit=100`, followed by `before=next_cursor`,
was sampled for **100 pages / 10,000 events**, newest first, down to
2026-09-03 18:59:56 UTC. Pagination was deliberately bounded, not exhausted.
There were 6,101 MONITOR records, 3,722 of them EXPORT. Older regimes included
14.0, 6.0 and 6.6 kW ceilings and are not pooled as the current regime.

Current 4.0 kW regime: **38 fresh-grid EXPORT monitor observations**, **3 actions**,
2026-10-07 16:01:00–17:32:18 UTC. Observed export range: **3.951–4.013 kW**.
35 adjacent same-action pairs had 16.17–30.06 s spacing (median 30.00 s).
Of 17 positive changes, empirical nearest-lower-rank p95 was **28 W** and
maximum **36 W (0.9% of cap)**. Maximum observed ceiling overshoot was
**13 W (0.325%)**. A 3% cushion is above the measured small-step fluctuations
and overshoot, rounded conservatively to a few percent rather than fitted
precisely to this small sample.

Action samples:

| Action | Samples | Export kW range |
|---|---:|---:|
| `acdf1e9a-9819-4b6c-ba1e-4d52036e1846` | 7 | 3.972–4.008 |
| `0815e66e-8afc-4a61-b454-c8ca05d82263` | 29 | 3.951–3.999 |
| `13e425ab-b955-4948-b3b6-572355a84364` | 2 | 3.988–4.013 |

Calculation: select MONITOR events with `predicate.kind=EXPORT`,
`predicate.site_limit_kw=4`, and `predicate.grid_telemetry_fresh=true`; sort by
`created_at`; compute differences in `snapshot.grid_export_kw` only between
adjacent rows of the same `action_id`. The p95 index is `floor(.95*(n-1))`
in sorted positive differences. These are controller observations, not verified
independent meter reports: polling can repeat source samples and misses
intra-sample peaks. The older 6.6 kW subset had 89 fresh observations across
9 actions and a maximum positive same-action step of **1.536 kW**; 3% does
**not** cover large load/PV changes. No future-excursion or trip-free guarantee.

## Verification scope

Non-actuating tests cover target arithmetic, no double margin, configuration
validation, planner/controller propagation, final HA setpoint clamping,
continued operation above the soft target but below the hard limit, and hard
trip plus restore/backoff at 4.013 kW. Existing fail-safe suites remain required.
Deploy only through the narrow `energy_optimizer` role; do not clear a lockout
or trigger export to demonstrate this change. Physical efficacy requires later
naturally occurring export observations and is not established by deployment.
