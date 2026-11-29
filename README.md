# energy-optimizer

Single-site home energy manager for a Sigen PV + battery system with optional EV/PHEV
charging, on the Pstryk dynamic-pricing tariff. A compact MILP selects native MSC,
bounded grid charge, or bounded export per interval and schedules EV charging.

The battery controller uses local Sigen Maximum Self Consumption (`LOCAL_MSC`) as
its steady state and enters Remote EMS only for bounded grid-charge or export actions.
**Actuation is gated by `EO_MODE`**:
it defaults to `dry_run` (plan + MQTT recommendations, no inverter writes).
Checkout defaults also leave the direction flags off, so that plan is local
self-consumption only. Setting `EO_MODE=control` actuates planned
`GRID_CHARGE` / `EXPORT` exceptions through Home Assistant (Sigen Remote EMS),
subject to a small fail-closed safety layer. EV relay control is a separate opt-in
(`EO_EV_CONTROL_ENABLED`) with fail-safe OFF and anti-cycling delays.

Settled Pstryk meter values are the sole source for billed import/export and historical
load calibration. PvOpti deliberately does not fall back to
Sigen grid counters when Pstryk has not settled an interval. Sigen is used only for
live behind-the-meter power, PV, battery, and SoC telemetry. Actual telemetry, prices,
settlements, actions, and dated site assumptions are retained indefinitely in SQLite;
forecasts and plans are bounded operational state.

Documentation:

- [design](./docs/DESIGN.md) — architecture, data flows, optimiser, safety model
- [native PV-surplus export](./docs/PV_SURPLUS_EXPORT.md) — charge-ceiling policy, recovery and production evidence
- [backup reserve](./docs/BACKUP_RESERVE.md) — grid-connected reserve synchronization and native/off-grid cutoff
- [current control transitions](./docs/CONTROL_TRANSITIONS.md) — OFF-first recovery,
  bounded boundary grace and source-distinct command verification
- [roadmap to production](./docs/ROADMAP.md) — assumptions, simplification plan, staged go-live
- [verified Sigenergy control contract](./docs/sigenergy-control-contract.md) — empirical inverter/HA behavior
- [`.env.example`](./.env.example) — configuration reference
- [`docs/archive/`](./docs/archive/) — superseded plans/designs, kept for history only

Ordinary coding, tests, and CI are non-actuating: they must not contact or control the
live inverter (use the HA emulator/fakes).

## Docker-first

Run only in Docker. Common tasks are in the `Makefile` and compose files:

- `compose.yml` — production-style run
- `compose.dev.yml` — hot-reload API + tests/lint

Multi-stage `Dockerfile` targets: `frontend`, `python-base`, `dev`, `runtime`. The SPA
is baked into the runtime image.

```bash
cp .env.example .env   # HA token, Pstryk key, MQTT, PV/site limits
docker compose up -d --build
```

| URL | Purpose |
|---|---|
| http://localhost:8320/ | SPA |
| http://localhost:8320/healthz | Liveness |
| http://localhost:8320/api/ | REST |
| http://localhost:8320/auth/login | OIDC login (when enabled) |

Local development leaves OIDC off. Production on the NAS uses Authentik
(`OIDC_ENABLED`, `APP_URL`, `SESSION_SECRET`, … — see `.env.example`).

The mobile-first dashboard follows the device's light/dark theme. It shows a
captured power overview and aligned price/power-plan charts, with secondary
information in expandable details. Use **Refresh** for a new snapshot; returning
to a tab also refreshes once its last request is at least five minutes old. There
is no background polling. Telemetry warnings describe source freshness at capture.

SQLite state lives in `./data` → `/data`.

```bash
docker compose logs -f
docker compose down
```

### Operational logging

The default `INFO` stream is event-focused rather than poll-focused:

- successful Home Assistant HTTP requests, APScheduler executor start/success records,
  and successful Uvicorn access lines are suppressed; sanitized application records retain
  HTTP 4xx responses at `WARNING` and 5xx responses at `ERROR`;
- healthy site/EV telemetry, repeated unchanged no-op EV decisions, and normal scheduler
  timings remain available at `DEBUG`; first/changed no-op safety decisions remain at `INFO`;
- stale/faulted telemetry, scheduler failures/misses, retries, control actions, fallback
  failures, and other warnings/errors remain visible;
- scheduler duration is promoted to `INFO` when a job takes at least five seconds.

Polling and control cadence are unchanged. Quieter logs must never be achieved by reducing
safety telemetry or heartbeat frequency.

## Develop

```bash
docker compose -f compose.dev.yml up --build              # API :8320
docker compose -f compose.dev.yml --profile frontend up frontend  # Vite :5173
make test        # pytest
make replay      # deterministic planner-neutral economic replay
make lint        # ruff
make typecheck   # mypy
make shell
```

## Configuration

All settings use the `EO_` env prefix (see `.env.example`). Required for real use:
`EO_HA_TOKEN`, `EO_PSTRYK_API_KEY`, MQTT credentials, PV planes, and site/inverter limits.

EV control (`EO_EV_CONTROL_ENABLED`) is off by default. When enabled and the vehicle
is freshly observed connected, planning targets `EO_EV_MORNING_TARGET_SOC_PCT`
(100% by default) by `EO_EV_READINESS_START_HOUR=9` in local time. During the readiness
window, from 09:00 to `EO_EV_READINESS_END_HOUR=18`, it recovers only
`EO_EV_MINIMUM_TARGET_SOC_PCT` (50% by default). After closing, the car gets the
cheapest published buy tariffs at or below `EO_EV_OPTIONAL_VALUE_PLN_KWH` until
the morning target is covered. The house battery can charge alongside it using
the remaining import headroom. If too little eligible time remains, the plan
reports the shortfall. Daytime top-ups still weigh solar, grid and stored energy.
`EO_EV_CHARGE_TO_100_ENTITY` requests the earliest eligible full charge.

While unplugged or with automatic EV control disabled, EV readiness remains diagnostic;
it does not add hypothetical charging to the executable battery/grid plan.
`EO_EV_EXPECTED_ABSENCE_MINUTES=30` (finite, nonnegative minutes) displays an informational
return estimate, anchored to the first persisted `EvTelemetry` unplugged
observation after the last known connected status—not the relay's `switch_changed`.
If connection/departure history is missing, the earliest retained unplugged observation
in the current episode is used. Unknown statuses do not establish a new connection.
Replans and service restarts reuse that timestamp. A missed return expires the estimate
(`expected_connection_at=null`, `expected_return_expired=true`), rather than enabling
future charging or sliding the clock forward. A measured reconnection ends the episode;
the next unplugging starts a new one.

With automatic control disabled, fresh measured charging is included once as fixed
load in the current remaining planning slot, bounded by energy needed to reach 100%.
Later slots do not assume continued manual charging. Manual charging starts/stops trigger
debounced replanning; no relay schedule or readiness guarantee is produced. Load history
excludes measured EV energy in either control mode, rejecting hours without covered
charger telemetry instead of treating missing readings as zero. The plan's EV commitment
records `control_enabled` and `observed_current_slot_ac_kwh` separately from scheduled
`planned_ac_kwh`. Missing/stale EV readings cannot invent charging demand.

Stationary battery control defaults to non-actuating: `EO_MODE=dry_run` and
`EO_BATTERY_CONTROL_ENABLED=false`. Live actuation needs `EO_MODE=control` and
`EO_BATTERY_CONTROL_ENABLED=true`, plus
`EO_BATTERY_CONTROL_GRID_CHARGE_ENABLED` and `EO_BATTERY_EXPORT_ENABLED` for
those bounded actions, and valid entity/limit/timing config.
There is no generic discharge authorization, supported-direction allowlist, manual
command API, or supervised re-entry UI. Those direction flags also decide whether
the plan may contain `GRID_CHARGE` / `EXPORT`. A fresh checkout leaves them off,
so dry-run plans local self-consumption only; turn the flags on while staying in
`dry_run` to shadow-plan exceptions without inverter writes. Compose reads
`EO_MODE` from `.env` and defaults to `dry_run`, so a fresh checkout is inert;
the deployed HpeNas inventory is what sets the live mode. The site runs unattended
live control — see [operations](./docs/OPERATIONS.md) for the gate values and
review cadence, the [roadmap](./docs/ROADMAP.md) for where that sits, and the
[Sigenergy control contract](./docs/sigenergy-control-contract.md) for what is
and is not physically characterized.

## Deployment

ansible-nas role `energy_optimizer` (GHCR pull or local build from this tree). Tag push
publishes to GHCR:

```bash
git tag v0.1.0 && git push origin v0.1.0
# ghcr.io/vanklompf/energy-optimizer:latest and :v0.1.0
EO_IMAGE=ghcr.io/vanklompf/energy-optimizer:latest docker compose up -d
```

## License

MIT
