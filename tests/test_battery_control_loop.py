from __future__ import annotations

import asyncio
import datetime as dt
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind, ActionSpec, ActionStatus
from energy_optimizer.action_store import create_for_interval, transition
from energy_optimizer.battery_control import ControlDirection
from energy_optimizer.battery_loop import _state_age_seconds
from energy_optimizer.config import SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST, Settings
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    HaError,
    HaState,
)
from energy_optimizer.mode_optimiser import Mode
from energy_optimizer.notifications import start_notification_period
from energy_optimizer.service import Service
from energy_optimizer.store import (
    BatteryActionRow,
    BatteryCommandEvent,
    BatteryNotificationPeriod,
    ControllerStateRow,
    EvTelemetry,
    PlanStep,
    Price,
    Run,
    Store,
    Telemetry,
)
from energy_optimizer.watchdog import watchdog_health_from_ha


def _controller_outcome(*, control, trigger_failure_reason=None):
    control.latency_ms = getattr(control, "latency_ms", 0.0)
    return SimpleNamespace(control=control, trigger_failure_reason=trigger_failure_reason,
                           verification={}, phase_timings_ms={})


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "db": ":memory:",
        # Most lifecycle fixtures use noon UTC; place their synthetic site at midnight.
        "pv_lat": 0.0,
        "pv_lon": 180.0,
        "mqtt_enabled": False,
        "battery_capacity_kwh": 18.08,
        "battery_max_charge_kw": 8.8,
        "battery_max_discharge_kw": 9.6,
        "site_import_limit_kw": 11.0,
        "site_export_limit_kw": 6.6,
        "inverter_limit_kw": 6.0,
        "battery_control_grid_charge_enabled": True,
        "battery_export_enabled": True,
        "battery_control_local_charge_limit_kw": 8.8,
        "battery_control_local_discharge_limit_kw": 9.6,
        "battery_control_local_charge_cutoff_pct": 100.0,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _service(settings: Settings | None = None) -> Service:
    store = Store(":memory:")
    store.create_all()
    return Service(settings or _settings(), store)


def _seed_plan(
    service: Service,
    now: dt.datetime,
    *,
    run_id: str = "run-1",
    pv_to_battery: float = 0.0,
    battery_to_load: float = 0.0,
    grid_to_battery: float = 0.0,
    battery_to_grid: float = 0.0,
) -> None:
    start = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    with service.store.session() as session:
        session.add(
            Run(
                run_id=run_id,
                ts=now,
                mode=service.settings.mode,
                horizon_hours=8,
                known_price_hours=8,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id=run_id,
                interval_start=start,
                dt_hours=0.25,
                planner_mode=(
                    Mode.GRID_CHARGE.value
                    if grid_to_battery > 0
                    else Mode.EXPORT.value
                    if battery_to_grid > 0
                    else Mode.LOCAL_MSC.value
                ),
                commanded_battery_kwh=(
                    grid_to_battery
                    if grid_to_battery > 0
                    else battery_to_load + battery_to_grid
                    if battery_to_grid > 0
                    else 0.0
                ),
                battery_charge_kwh=pv_to_battery + grid_to_battery,
                battery_discharge_kwh=battery_to_load + battery_to_grid,
                grid_import_kwh=grid_to_battery,
                grid_export_kwh=battery_to_grid,
            )
        )


def _state(entity_id: str, value: str, now: dt.datetime) -> HaState:
    return HaState(entity_id=entity_id, state=value, last_updated=now, attributes={})


def _seed_active_action(
    service: Service,
    now: dt.datetime,
    *,
    kind: ActionKind,
    status: ActionStatus = ActionStatus.ACTIVE,
    requested_power_kw: float = 2.0,
) -> str:
    start = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    with service.store.session() as session:
        action, _ = create_for_interval(
            session,
            ActionSpec(
                interval_start=start,
                interval_end=start + dt.timedelta(minutes=15),
                source_run_id="run-1",
                kind=kind,
                requested_power_kw=requested_power_kw,
                target_energy_kwh=0.5,
                cutoff_soc_pct=100.0 if kind is ActionKind.GRID_CHARGE else 15.0,
                charge_mode=SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST
                if kind is ActionKind.GRID_CHARGE else None,
            ),
        )
        if status is not ActionStatus.QUEUED:
            assert transition(
                session,
                action.action_id,
                expected=ActionStatus.QUEUED,
                target=ActionStatus.STARTING,
                now=now,
            )
        if status is ActionStatus.ACTIVE:
            assert transition(
                session,
                action.action_id,
                expected=ActionStatus.STARTING,
                target=ActionStatus.ACTIVE,
                now=now,
            )
        return action.action_id


async def test_action_retains_exact_charge_mode_across_configuration_change():
    now = dt.datetime(2026, 8, 27, 22, 5, tzinfo=dt.UTC)
    service = _service()
    _seed_plan(service, now, grid_to_battery=0.5)
    intent, *_ = service.build_battery_control_intent(now)
    assert intent.charge_mode == SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST
    with service.store.session() as session:
        action, _ = create_for_interval(session, ActionSpec(
            interval_start=intent.interval_start, interval_end=intent.expiry,
            source_run_id="run-1", kind=ActionKind.GRID_CHARGE,
            requested_power_kw=2, target_energy_kwh=0.5, cutoff_soc_pct=100,
            charge_mode=intent.charge_mode,
        ))
    service.settings.battery_control_charge_strategy = "pv_first"
    restored = service._intent_from_action(action)
    assert restored.charge_mode == SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST
    assert json.loads(action.intent_json)["charge_mode"] == restored.charge_mode


def test_service_planner_uses_configured_charge_strategy():
    service = _service(_settings(battery_control_charge_strategy="pv_first"))
    p = service.optimiser_params()
    assert p.charge_strategy == "pv_first"


@pytest.mark.parametrize("metadata, expected", [
    (None, "charge_strategy_missing_or_changed"),
    (SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST, "solar_possible_legacy_blocked"),
])
async def test_active_legacy_charge_returns_local_without_trusting_suppressed_zero(
    monkeypatch, metadata, expected,
):
    service = _service(_settings(pv_lat=51.9, pv_lon=19.1))
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        action.intent_json = json.dumps({"charge_mode": metadata})
    calls = []
    async def restore(*args):
        calls.append(args)
        return {"result": "restored"}
    monkeypatch.setattr(service, "_restore_action", restore)
    await service._resume_action(action_id, now, asyncio.Event())
    assert calls[0][2] == expected


async def test_capability_discovery_requires_selected_charge_mode(monkeypatch):
    service = _service(_settings(ha_token="test", battery_control_charge_strategy="pv_first"))
    captured = []
    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
    class Adapter:
        def __init__(self, *args, **kwargs): captured.append(kwargs["required_modes"])
        async def discover_capabilities(self): raise RuntimeError("offline discovery")
    monkeypatch.setattr("energy_optimizer.service.HaClient", Ha)
    monkeypatch.setattr("energy_optimizer.service.SigenHaAdapter", Adapter)
    await service.reconcile_capabilities()
    assert "Command Charging (PV First)" in captured[0]
    assert "Command Charging (Grid First)" not in captured[0]


async def test_authorization_exposes_daylight_strategy_blocker(monkeypatch):
    service = _service(_settings(pv_lat=51.9, pv_lon=19.1))
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=0.5)
    intent, run, start, age = service.build_battery_control_intent(now)
    async def watchdog(*args): return True, "ok"
    monkeypatch.setattr(service, "_watchdog_health", watchdog)
    report, _ = await service._evaluate_battery_authorization(
        intent, now=now, interval_start=start, plan_age=age,
        lease_held=True, shadow=False, source_run_id=run,
    )
    assert "solar_possible_legacy_blocked" in report.control_blockers


async def test_watchdog_health_requires_ready_and_fresh_ack() -> None:
    now = dt.datetime(2026, 8, 27, 12, tzinfo=dt.UTC)
    healthy, reason = watchdog_health_from_ha(
        _state("binary_sensor.ready", "on", now),
        _state("input_datetime.ack", "2026-08-27 14:00:00", now),
        now=now,
        timezone="Europe/Warsaw",
        expiry_seconds=60,
    )
    assert healthy is True
    assert reason == "ok"


async def test_plan_translation_delegates_local_flows_to_msc() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    service = _service()
    _seed_plan(service, now, pv_to_battery=0.5, battery_to_load=0.2)

    intent, run_id, interval_start, _ = service.build_battery_control_intent(now)

    assert run_id == "run-1"
    assert interval_start == now.replace(minute=0)
    assert intent.direction is ControlDirection.IDLE


async def test_plan_translation_commands_total_export_discharge() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    service = _service()
    _seed_plan(service, now, battery_to_load=0.25, battery_to_grid=0.5)

    intent, *_ = service.build_battery_control_intent(now)

    assert intent.direction is ControlDirection.DISCHARGE
    assert intent.export is True
    assert intent.requested_power_kw == 3.0


async def test_latest_failed_planning_attempt_blocks_older_actionable_plan() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    service = _service()
    _seed_plan(service, now, grid_to_battery=1.0)
    with service.store.session() as session:
        session.add(
            Run(
                run_id="run-2",
                ts=now + dt.timedelta(seconds=1),
                mode=service.settings.mode,
                horizon_hours=8,
                known_price_hours=8,
                status="blocked",
            )
        )

    with pytest.raises(
        ValueError, match="latest planning attempt is not actionable: blocked"
    ):
        service.build_battery_control_intent(now)


async def test_latest_low_confidence_plan_remains_available_as_dry_run_shadow() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    service = _service()
    _seed_plan(service, now, grid_to_battery=1.0)
    with service.store.session() as session:
        run = session.get(Run, "run-1")
        assert run is not None
        run.status = "low_confidence"

    intent, run_id, *_ = service.build_battery_control_intent(now)

    assert run_id == "run-1"
    assert intent.direction is ControlDirection.CHARGE


async def test_queued_claim_is_released_when_source_plan_is_superseded() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    service = _service()
    action_id = _seed_active_action(
        service, now, kind=ActionKind.GRID_CHARGE, status=ActionStatus.QUEUED
    )
    with service.store.session() as session:
        session.add_all(
            [
                Run(
                    run_id="run-1",
                    ts=now - dt.timedelta(seconds=30),
                    mode=service.settings.mode,
                    horizon_hours=8,
                    known_price_hours=8,
                    status="ok",
                ),
                Run(
                    run_id="run-2",
                    ts=now,
                    mode=service.settings.mode,
                    horizon_hours=8,
                    known_price_hours=8,
                    status="blocked",
                ),
            ]
        )

    result = await service._resume_action(action_id, now, asyncio.Event())

    assert result["result"] == "deferred"
    assert result["reason"] == "source_plan_superseded"
    with service.store.session() as session:
        assert session.get(BatteryActionRow, action_id) is None


async def test_dry_run_reports_exception_without_persisting_action() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    service = _service()
    _seed_plan(service, now, grid_to_battery=1.0)

    result = await service.control_battery(now)

    assert result["result"] == "shadow"
    assert result["direction"] == "CHARGE"
    assert result["requested_power_kw"] == 4.0
    with service.store.session() as session:
        assert session.query(BatteryActionRow).count() == 0


async def test_foreign_lease_blocks_action_reconciliation() -> None:
    from energy_optimizer.control_store import try_acquire_lease

    now = dt.datetime.now(tz=dt.UTC)
    service = _service()
    with service.store.session() as session:
        assert try_acquire_lease(session, owner_id="other", ttl_seconds=120, now=now)

    assert (await service.control_battery(now))["result"] == "lease_conflict"


async def test_failed_local_restore_persists_recovery_and_retries(monkeypatch) -> None:
    values = _settings().model_dump()
    values.update(mode="control", battery_control_enabled=True, ha_token="token")
    settings = Settings.model_construct(**values)
    service = _service(settings)

    attempts: list[str] = []

    class FailingHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            attempts.append("attempt")
            raise HaError("unreachable")

        async def __aexit__(self, *args) -> None:
            return None

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FailingHa)

    first = await service.reconcile_battery_on_startup()
    repeated = await service.control_battery()

    assert first["result"] == "recovery_required"
    assert repeated["result"] == "recovery_required"
    assert len(attempts) == 2
    with service.store.session() as session:
        assert session.get(ControllerStateRow, "current").state == "RECOVERY_REQUIRED"


@pytest.mark.parametrize("planning_state", ["idle", "paused", "failed"])
async def test_expired_active_action_finishes_only_after_verified_local(
    monkeypatch, planning_state
) -> None:
    values = _settings().model_dump()
    values.update(mode="control", battery_control_enabled=True, ha_token="token")
    settings = Settings.model_construct(**values)
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 16, tzinfo=dt.UTC)
    start = now.replace(minute=0, second=0, microsecond=0)
    with service.store.session() as session:
        action, _ = create_for_interval(
            session,
            ActionSpec(
                interval_start=start,
                interval_end=start + dt.timedelta(minutes=15),
                source_run_id="run-1",
                kind=ActionKind.GRID_CHARGE,
                requested_power_kw=2.0,
                target_energy_kwh=0.5,
                cutoff_soc_pct=100.0,
            ),
        )
        assert transition(
            session,
            action.action_id,
            expected=ActionStatus.QUEUED,
            target=ActionStatus.STARTING,
        )
        assert transition(
            session,
            action.action_id,
            expected=ActionStatus.STARTING,
            target=ActionStatus.ACTIVE,
        )
        action_id = action.action_id

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get_states(self, entity_ids):
            states = {
                ENTITY_BATTERY_POWER: _state(ENTITY_BATTERY_POWER, "2.0", now),
                ENTITY_GRID_IMPORT_POWER: _state(ENTITY_GRID_IMPORT_POWER, "2.4", now),
                ENTITY_GRID_EXPORT_POWER: _state(ENTITY_GRID_EXPORT_POWER, "0", now),
                ENTITY_SOC: _state(ENTITY_SOC, "50", now),
                ENTITY_EMS_MODE: _state(ENTITY_EMS_MODE, "Remote EMS", now),
                settings.battery_control_remote_ems_switch_entity: _state(
                    settings.battery_control_remote_ems_switch_entity, "on", now
                ),
                settings.battery_control_mode_select_entity: _state(
                    settings.battery_control_mode_select_entity,
                    SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST,
                    now,
                ),
            }
            return {entity_id: states.get(entity_id) for entity_id in entity_ids}

    class VerifiedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True,
                    entity_readback={"remote_ems": "off", "ems_mode": "Maximum Self Consumption"},
                    failure_reason=None,
                )
            )

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedController
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def prepare():
        entered.set()
        await release.wait()
        raise RuntimeError("forecast unavailable")

    planning = None
    if planning_state != "idle":
        planning = asyncio.create_task(service.run_optimise(prepare=prepare))
        await asyncio.wait_for(entered.wait(), 1)
        if planning_state == "failed":
            release.set()
            with pytest.raises(RuntimeError, match="forecast unavailable"):
                await planning
    try:
        result = await asyncio.wait_for(service.control_battery(now), 1)
        if planning_state == "paused":
            assert service._planning_in_progress
    finally:
        if planning is not None and not planning.done():
            planning.cancel()
            with pytest.raises(asyncio.CancelledError):
                await planning

    assert result["result"] == "completed"
    assert result["verified_local"] is True
    with service.store.session() as session:
        row = session.get(BatteryActionRow, action_id)
        assert row.status == ActionStatus.COMPLETED.value
        assert session.get(ControllerStateRow, "current").state == "LOCAL_MSC"


async def test_concurrent_control_cycles_are_serialized_and_cancellation_releases_lock(monkeypatch):
    service = _service()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def drive(now, lease_lost):
        calls.append(now)
        entered.set()
        await release.wait()
        return {"result": "local_steady"}

    monkeypatch.setattr(service, "_drive_battery_action", drive)
    first = asyncio.create_task(service.control_battery())
    await asyncio.wait_for(entered.wait(), 1)
    waiting = asyncio.Event()

    async def second_cycle():
        waiting.set()
        return await service.control_battery()

    second = asyncio.create_task(second_cycle())
    await asyncio.wait_for(waiting.wait(), 1)
    assert len(calls) == 1
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert (await asyncio.wait_for(second, 1))["result"] == "local_steady"
    assert len(calls) == 2
    assert not service._battery_control_lock.locked()


async def test_heartbeat_reports_local_msc_for_healthy_no_action(monkeypatch) -> None:
    service = _service()
    with service.store.session() as session:
        from energy_optimizer.control_store import try_acquire_lease

        assert try_acquire_lease(
            session, owner_id=service.controller_owner_id, ttl_seconds=120
        )
    service._battery_lease_healthy = True
    service._last_battery_cycle_at = dt.datetime.now(tz=dt.UTC)

    await service.publish_battery_heartbeat()

    with service.store.session() as session:
        state = session.get(ControllerStateRow, "current")
        assert state.last_heartbeat_at is not None


async def test_heartbeat_stops_when_control_cycle_is_stale() -> None:
    service = _service()
    with service.store.session() as session:
        from energy_optimizer.control_store import try_acquire_lease

        assert try_acquire_lease(
            session, owner_id=service.controller_owner_id, ttl_seconds=120
        )
    service._battery_lease_healthy = True
    service._last_battery_cycle_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=61)

    await service.publish_battery_heartbeat()

    with service.store.session() as session:
        assert session.get(ControllerStateRow, "current") is None


@pytest.mark.parametrize(
    "trigger_reason,expected_status,expected_result",
    [
        ("wrong_ems_mode", ActionStatus.FAILED, "failed"),
        ("solar_now_sufficient", ActionStatus.CANCELLED, "cancelled"),
        ("pv_first_outside_verified_region", ActionStatus.CANCELLED, "cancelled"),
        ("site_import_headroom_exhausted", ActionStatus.CANCELLED, "cancelled"),
        ("live_grid_charge_below_actionable_meter_effect", ActionStatus.CANCELLED, "cancelled"),
        ("live_export_below_actionable_meter_effect", ActionStatus.CANCELLED, "cancelled"),
        (
            "site_export_headroom_exhausted",
            ActionStatus.CANCELLED,
            "cancelled",
        ),
    ],
)
async def test_entry_fallback_uses_reason_appropriate_terminal_status(
    monkeypatch, trigger_reason: str, expected_status: ActionStatus, expected_result: str
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    settings = Settings.model_construct(**base)
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=0.5)
    start = now.replace(minute=0, second=0, microsecond=0)
    with service.store.session() as session:
        action, _ = create_for_interval(
            session,
            ActionSpec(
                interval_start=start,
                interval_end=start + dt.timedelta(minutes=15),
                source_run_id="run-1",
                kind=ActionKind.GRID_CHARGE,
                requested_power_kw=2.0,
                target_energy_kwh=0.3,
                cutoff_soc_pct=100.0,
            ),
        )
        action_id = action.action_id
        intent = service._intent_from_action(action)

    async def authorized(*args, **kwargs):
        return SimpleNamespace(control_authorized=True, control_blockers=[]), {}

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

    class FallbackOutcomeController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def apply_intent(self, *args, **kwargs):
            return _controller_outcome(
                trigger_failure_reason=trigger_reason,
                control=SimpleNamespace(
                    failure_reason=None,
                    physical_verified=True,
                    observed_state=None,
                    entity_readback={"remote_ems": "off"},
                    commanded_power_kw=None,
                    latency_ms=1.0,
                ),
            )

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True,
                    entity_readback={"remote_ems": "off"},
                    failure_reason=None,
                )
            )

    monkeypatch.setattr(service, "_evaluate_battery_authorization", authorized)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController",
        FallbackOutcomeController,
    )

    result = await service._start_action(action_id, intent, 0.0, now, asyncio.Event())

    assert result["result"] == expected_result
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        assert action.status == expected_status.value
        state = session.get(ControllerStateRow, "current")
        assert state.state == "LOCAL_MSC"
        assert (state.lockout_until is not None) == (expected_status is ActionStatus.FAILED)


def test_soc_age_uses_fresh_reports_when_value_is_unchanged() -> None:
    now = dt.datetime(2026, 9, 1, 7, 4, 28, tzinfo=dt.UTC)
    state = HaState(
        entity_id=ENTITY_SOC,
        state="17.7",
        last_updated=now - dt.timedelta(seconds=312),
        attributes={},
        last_reported=now - dt.timedelta(seconds=4),
    )

    assert _state_age_seconds(state, now) == 312
    assert _state_age_seconds(state, now, use_last_reported=True) == 4


@pytest.mark.parametrize("repeated_action", [False, True])
async def test_verified_command_notifies_after_becoming_active(
    monkeypatch, repeated_action
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=0.5)
    action_id = _seed_active_action(
        service, now, kind=ActionKind.GRID_CHARGE, status=ActionStatus.QUEUED
    )
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        intent = service._intent_from_action(action)
        if repeated_action:
            previous, _ = create_for_interval(
                session,
                ActionSpec(
                    interval_start=intent.interval_start - dt.timedelta(minutes=15),
                    interval_end=intent.interval_start,
                    source_run_id="run-0",
                    kind=ActionKind.GRID_CHARGE,
                    requested_power_kw=2.0,
                    target_energy_kwh=0.5,
                    cutoff_soc_pct=100.0,
                ),
            )
            previous.status = ActionStatus.COMPLETED.value
            previous.reason = "interval_expired"
            previous.active_at = intent.interval_start - dt.timedelta(minutes=15)

    if repeated_action:
        start_notification_period(
            service.store, service.settings, action_id=previous.action_id,
            power_kw=2.0, now=intent.interval_start - dt.timedelta(minutes=15),
        )

    async def authorized(*args, **kwargs):
        return SimpleNamespace(control_authorized=True, control_blockers=[]), {}

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

    class VerifiedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def apply_intent(self, *args, **kwargs):
            return _controller_outcome(
                trigger_failure_reason=None,
                control=SimpleNamespace(
                    failure_reason=None,
                    physical_verified=True,
                    observed_state=SimpleNamespace(value="REMOTE_GRID_CHARGE"),
                    entity_readback={},
                    commanded_power_kw=2.0,
                    latency_ms=1.0,
                ),
            )

    notifications: list[dict[str, object]] = []

    async def notify(*args, **kwargs) -> None:
        notifications.append(kwargs)

    monkeypatch.setattr(service, "_evaluate_battery_authorization", authorized)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedController
    )
    monkeypatch.setattr("energy_optimizer.battery_loop.send_battery_notification", notify)

    result = await service._start_action(action_id, intent, 0.0, now, asyncio.Event())

    assert result["result"] == "active"
    assert notifications == (
        []
        if repeated_action
        else [
            {
                "title": "PvOpti: Grid import planned",
                "message": "Grid import planned: 14:05–14:15\n- 14:05–14:15: 2.0 kW",
                "tags": "battery,arrow_up",
            }
        ]
    )


async def test_export_notification_reports_clamped_command_power(monkeypatch) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, battery_to_grid=0.5)
    action_id = _seed_active_action(
        service,
        now,
        kind=ActionKind.EXPORT,
        status=ActionStatus.QUEUED,
        requested_power_kw=7.2,
    )
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        intent = service._intent_from_action(action)

    async def authorized(*args, **kwargs):
        return SimpleNamespace(control_authorized=True, control_blockers=[]), {}

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

    class ClampedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def apply_intent(self, *args, **kwargs):
            return _controller_outcome(
                trigger_failure_reason=None,
                control=SimpleNamespace(
                    failure_reason=None,
                    physical_verified=True,
                    observed_state=SimpleNamespace(value="REMOTE_EXPORT"),
                    entity_readback={},
                    commanded_power_kw=6.6,
                    latency_ms=1.0,
                ),
            )

    notifications: list[dict[str, object]] = []

    async def notify(*args, **kwargs) -> None:
        notifications.append(kwargs)

    monkeypatch.setattr(service, "_evaluate_battery_authorization", authorized)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", ClampedController
    )
    monkeypatch.setattr("energy_optimizer.battery_loop.send_battery_notification", notify)

    result = await service._start_action(action_id, intent, 0.0, now, asyncio.Event())

    assert result["result"] == "active"
    assert notifications == [
        {
            "title": "PvOpti: Battery export planned",
            "message": "Battery export planned: 14:05–14:15\n- 14:05–14:15: 6.6 kW",
            "tags": "battery,arrow_down",
        }
    ]
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        assert action.requested_power_kw == 6.6
        assert 0 < action.target_energy_kwh <= min(6.6 / 6, 2.0)


@pytest.mark.parametrize("pv_kw,authorized", [(5.349, True), (6.5, False)])
async def test_export_authorizes_clamped_live_headroom(monkeypatch, pv_kw, authorized) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, battery_to_grid=1.266)
    with service.store.session() as session:
        session.add(Price(
            interval_start=now.replace(minute=0), buy_gross=1.0,
            full_price=1.0, sell_gross=0.8, source="api",
        ))
        session.add(Telemetry(
            ts=now, soc_pct=80.0, batt_charge_kw=0.0, batt_discharge_kw=0.0,
            pv_kw=pv_kw, load_kw=0.225, grid_import_kw=0.0,
            grid_export_kw=pv_kw - 0.225, ems_mode="Maximum Self Consumption", stale=False,
        ))

    async def healthy_watchdog(_now):
        return True, "ok"

    monkeypatch.setattr(service, "_watchdog_health", healthy_watchdog)
    intent, run_id, interval_start, age = service.build_battery_control_intent(now)
    report, _ = await service._evaluate_battery_authorization(
        intent, now=now, interval_start=interval_start, plan_age=age,
        lease_held=True, shadow=False, source_run_id=run_id,
    )
    assert report.control_authorized is authorized
    assert ("live_export_headroom_exceeded" in report.control_blockers) is not authorized


@pytest.mark.parametrize("announced", [False, True])
async def test_verified_failed_action_notifies_lockout(monkeypatch, announced) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.EXPORT)
    if announced:
        start_notification_period(
            service.store, service.settings, action_id=action_id, power_kw=2, now=now,
        )
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

    class VerifiedFallbackController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True, entity_readback={}, failure_reason=None
                )
            )

    notifications: list[dict[str, object]] = []

    async def notify(*args, **kwargs) -> None:
        notifications.append(kwargs)

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedFallbackController
    )
    monkeypatch.setattr("energy_optimizer.battery_loop.send_battery_notification", notify)

    result = await service._restore_action(
        action_id, ActionStatus.FAILED, "monitor_grid_flow_invalid", asyncio.Event()
    )

    assert result["result"] == "failed"
    assert notifications == [
        {
            "title": "PvOpti: battery control lockout",
            "message": "Battery control locked out after monitor_grid_flow_invalid. "
            "Local Maximum Self Consumption was restored." + (
                " Battery export ended early at 14:05; planned until 14:15. "
                "Reason: monitor grid flow invalid." if announced else ""
            ),
            "tags": "battery,rotating_light",
        }
    ]


@pytest.mark.parametrize(
    "reason,remaining_minutes,elapsed_minutes,replan_mode,early",
    [
        ("interval_expired", 60, 15, None, False),
        ("interval_expired", 15, 15, None, False),
        ("target_energy_reached", 60, 14, None, False),
        ("target_energy_reached", 15, 12, None, True),
        ("target_energy_reached", 15, 12, "EXPORT", False),
        ("target_energy_reached", 60, 12, "LOCAL_MSC", True),
        ("export_soc_cutoff", 60, 10, None, True),
        ("site_export_headroom_exhausted", 60, 10, None, True),
    ],
)
async def test_export_period_restore_notifications(
    monkeypatch, reason, remaining_minutes, elapsed_minutes, replan_mode, early,
) -> None:
    service = _service()
    now = dt.datetime(2026, 8, 27, 12, tzinfo=dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.EXPORT)
    if replan_mode is not None:
        _seed_plan(service, now, battery_to_grid=0.5)
        with service.store.session() as session:
            session.add(PlanStep(
                run_id="run-1", interval_start=now + dt.timedelta(minutes=15),
                dt_hours=0.25, planner_mode=replan_mode, commanded_battery_kwh=0.5,
            ))
    with service.store.session() as session:
        session.add(BatteryNotificationPeriod(
            key="current", action_id=action_id, kind="EXPORT",
            planned_end=now + dt.timedelta(minutes=remaining_minutes),
            interval_end=now + dt.timedelta(minutes=15),
        ))

    class FakeHa:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Controller:
        def __init__(self, *args, **kwargs):
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(control=SimpleNamespace(
                physical_verified=True, entity_readback={}, failure_reason=None,
            ))

    notifications = []

    async def notify(*args, **kwargs):
        notifications.append(kwargs)

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr("energy_optimizer.sigenergy_control.SigenergyController", Controller)
    monkeypatch.setattr("energy_optimizer.battery_loop.send_battery_notification", notify)
    monkeypatch.setattr(
        "energy_optimizer.battery_loop.utcnow",
        lambda: now + dt.timedelta(minutes=elapsed_minutes),
    )
    await service._restore_action(
        action_id, ActionStatus.COMPLETED, reason, asyncio.Event(),
    )
    assert len(notifications) == int(early)
    if early:
        assert notifications[0]["title"] == "PvOpti: Battery export ended early"
    else:
        # Normal slot cleanup must leave the announcement available for handoff.
        with service.store.session() as session:
            assert session.get(BatteryNotificationPeriod, "current") is not None


async def test_replanned_local_period_notifies_early_once(monkeypatch) -> None:
    service = _service()
    now = dt.datetime(2026, 8, 27, 12, 15, tzinfo=dt.UTC)
    _seed_plan(service, now)  # Replanning now selects local self-consumption.
    with service.store.session() as session:
        session.add(BatteryNotificationPeriod(
            key="current", action_id="previous-slot", kind="EXPORT",
            planned_end=now + dt.timedelta(minutes=45), interval_end=now,
        ))
    notifications = []

    async def notify(*args, **kwargs):
        notifications.append(kwargs)

    monkeypatch.setattr("energy_optimizer.battery_loop.send_battery_notification", notify)
    assert (await service.control_battery(now))["result"] == "local_steady"
    assert (await service.control_battery(now))["result"] == "local_steady"
    assert len(notifications) == 1
    assert "ended early at 14:15; planned until 15:00" in notifications[0]["message"]


async def test_export_below_actionable_meter_effect_is_cancelled_before_entry(
    monkeypatch,
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, battery_to_grid=0.15)
    with service.store.session() as session:
        session.add(
            Price(
                interval_start=now.replace(minute=0, second=0, microsecond=0),
                buy_gross=1.0,
                full_price=1.0,
                sell_gross=0.8,
                source="api",
            )
        )
        session.add(
            Telemetry(
                ts=now,
                soc_pct=80.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.2,
                pv_kw=0.0,
                load_kw=0.25,
                grid_import_kw=0.0,
                grid_export_kw=0.0,
                ems_mode="Maximum Self Consumption",
                stale=False,
            )
        )

    async def healthy_watchdog(_now):
        return True, "ok"

    monkeypatch.setattr(service, "_watchdog_health", healthy_watchdog)

    result = await service.control_battery(now=now)

    assert result["result"] == "cancelled"
    assert result["reason"] == (
        "control_blocked:live_export_below_actionable_meter_effect"
    )


@pytest.mark.parametrize("ev_switching", [False, True])
async def test_grid_charge_without_live_import_headroom_is_cancelled_before_entry(
    monkeypatch, ev_switching,
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token",
                ev_control_enabled=ev_switching)
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=1.0)
    with service.store.session() as session:
        session.add(
            Price(
                interval_start=now.replace(minute=0, second=0, microsecond=0),
                buy_gross=0.2,
                full_price=0.2,
                sell_gross=0.1,
                source="api",
            )
        )
        session.add(
            Telemetry(
                ts=now,
                soc_pct=40.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.0,
                pv_kw=0.0,
                load_kw=11.0,
                grid_import_kw=11.0,
                grid_export_kw=0.0,
                ems_mode="Maximum Self Consumption",
                stale=False,
            )
        )

    async def healthy_watchdog(_now):
        return True, "ok"

    monkeypatch.setattr(service, "_watchdog_health", healthy_watchdog)

    if ev_switching:
        async with service._ev_control_lock:
            result = await service.control_battery(now=now)
    else:
        result = await service.control_battery(now=now)

    assert result["result"] == "cancelled"
    assert str(result["reason"]).endswith("live_grid_charge_headroom_exceeded")


@pytest.mark.parametrize("next_plan", ["unchanged", "new_charge", "local", "expired"])
async def test_ev_start_defers_battery_until_it_can_use_the_latest_plan(
    monkeypatch, next_plan,
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ev_control_enabled=True,
                ha_token="token")
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 0, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=1.5)

    def seed_measurements(at, *, ev_power_kw=None):
        with service.store.session() as session:
            session.add(Telemetry(
                ts=at, soc_pct=40.0, batt_charge_kw=0.0, batt_discharge_kw=0.0,
                pv_kw=0.0, load_kw=0.5 + (ev_power_kw or 0.0),
                grid_import_kw=0.5 + (ev_power_kw or 0.0), grid_export_kw=0.0,
                ems_mode="Maximum Self Consumption", stale=False,
            ))
            if ev_power_kw is not None:
                session.add(EvTelemetry(
                    ts=at, switch_on=True, switch_changed=now, power_kw=ev_power_kw,
                ))

    with service.store.session() as session:
        session.add(Price(
            interval_start=now.replace(second=0), buy_gross=0.2,
            full_price=0.2, sell_gross=0.1, source="api",
        ))
    seed_measurements(now - dt.timedelta(seconds=1))
    monkeypatch.setattr(service, "_watchdog_health", AsyncMock(return_value=(True, "ok")))
    apply_intent = AsyncMock(return_value=_controller_outcome(control=SimpleNamespace(
        failure_reason=None, physical_verified=True, observed_state=None,
        entity_readback={}, commanded_power_kw=None,
    )))
    old = now - dt.timedelta(seconds=1)
    s = service.settings
    states = {
        s.ev_switch_entity: HaState(s.ev_switch_entity, "on", now, {}, last_changed=now),
        s.ev_power_entity: _state(s.ev_power_entity, "1800", old),
        ENTITY_CONSUMED_POWER: _state(ENTITY_CONSUMED_POWER, "2.3", old),
        ENTITY_GRID_IMPORT_POWER: _state(ENTITY_GRID_IMPORT_POWER, "2.3", old),
        ENTITY_GRID_EXPORT_POWER: _state(ENTITY_GRID_EXPORT_POWER, "0", old),
    }
    ha = SimpleNamespace(get_states=AsyncMock(return_value=states))
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", lambda *a, **k: nullcontext(ha))
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController",
        lambda *a, **k: SimpleNamespace(apply_intent=apply_intent),
    )

    async with service._ev_control_lock:
        result = await service.control_battery(now)
    assert result == {"result": "deferred", "reason": "ev_control_transaction_in_progress"}

    waiting_at = now + dt.timedelta(seconds=10)
    with service.store.session() as session:
        # A recently collected sample still describes the state before the relay switched.
        session.add(EvTelemetry(ts=old, switch_on=False, power_kw=0.0))
    result = await service.control_battery(waiting_at)
    assert result["result"] == "deferred"
    assert str(result["reason"]).split(",") == [
        "ev_start_waiting_for_site_measurement", "ev_start_waiting_for_measured_load",
    ]
    apply_intent.assert_not_awaited()
    with service.store.session() as session:
        assert session.scalars(select(BatteryActionRow)).all() == []
        events = session.scalars(select(BatteryCommandEvent)).all()
        assert [event.phase for event in events] == ["DEFER", "DEFER"]
        assert all(json.loads(event.physical_json)["ha_writes"] == 0 for event in events)

    # EV and site report independently. Re-reading a cached site value is not enough.
    states[s.ev_power_entity].last_reported = waiting_at
    result = await service.control_battery(waiting_at)
    assert result == {"result": "deferred", "reason": "ev_start_waiting_for_site_measurement"}
    for entity in (ENTITY_CONSUMED_POWER, ENTITY_GRID_IMPORT_POWER, ENTITY_GRID_EXPORT_POWER):
        states[entity].last_reported = waiting_at
    states[s.ev_power_entity].last_reported = now  # At the edge, not after it.
    result = await service.control_battery(waiting_at)
    assert result == {"result": "deferred", "reason": "ev_start_waiting_for_measured_load"}
    apply_intent.assert_not_awaited()

    retry_at = now + dt.timedelta(minutes=1)
    if next_plan in {"new_charge", "local"}:
        _seed_plan(service, retry_at, run_id="run-2",
                   grid_to_battery=1.0 if next_plan == "new_charge" else 0.0)
    if next_plan == "expired":
        retry_at = now.replace(minute=15, second=0)
    seed_measurements(retry_at, ev_power_kw=1.8)
    for state in states.values():
        state.last_reported = retry_at
    result = await service.control_battery(retry_at)
    if next_plan in {"local", "expired"}:
        assert result["result"] == "local_steady"
        apply_intent.assert_not_awaited()
        return

    assert result["result"] == "active"
    monkeypatch.setattr(service, "_monitor_action", AsyncMock(return_value={"result": "active"}))
    await service.control_battery(retry_at + dt.timedelta(seconds=30))
    apply_intent.assert_awaited_once()
    with service.store.session() as session:
        action = session.scalars(select(BatteryActionRow)).one()
        assert action.attempt_count == 1
        assert action.source_run_id == ("run-2" if next_plan == "new_charge" else "run-1")
        power_kw = 4.0 if next_plan == "new_charge" else 6.0
        assert action.requested_power_kw == power_kw
        assert action.target_energy_kwh == pytest.approx(power_kw * (13 * 60 + 55) / 3600,
                                                         abs=0.001)


@pytest.mark.parametrize("wait_for", ["cooldown", "replan_charge", "replan_local"])
async def test_prewrite_wait_keeps_slot_for_fresh_authorization(monkeypatch, wait_for):
    from energy_optimizer.control_store import set_lockout

    settings = _settings().model_copy(update={"mode": "control", "battery_control_enabled": True})
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 0, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=1.0)
    with service.store.session() as session:
        session.add(Price(interval_start=now, buy_gross=0.2, sell_gross=0.1, source="api"))
        session.add(Telemetry(ts=now, soc_pct=40, batt_charge_kw=0, batt_discharge_kw=0,
                              pv_kw=0, load_kw=1, grid_import_kw=1, grid_export_kw=0, stale=False))
        if wait_for == "cooldown":
            set_lockout(session, reason="previous_slot_fault", duration_seconds=20, now=now)

    async def watchdog(_now):
        if wait_for.startswith("replan"):
            _seed_plan(service, now + dt.timedelta(seconds=1), run_id="run-2",
                       grid_to_battery=0.5 if wait_for == "replan_charge" else 0.0)
        return True, "ok"

    monkeypatch.setattr(service, "_watchdog_health", watchdog)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", lambda *a, **k: nullcontext())
    apply = AsyncMock(return_value=_controller_outcome(control=SimpleNamespace(
        failure_reason=None, physical_verified=True, observed_state=None, entity_readback={},
        commanded_power_kw=None,
    )))
    monkeypatch.setattr("energy_optimizer.sigenergy_control.SigenergyController",
                        lambda *a, **k: SimpleNamespace(apply_intent=apply))
    result = await service.control_battery(now)
    reason = "control_backoff_active" if wait_for == "cooldown" else "source_plan_superseded"
    assert result == {"result": "deferred", "reason": reason}
    apply.assert_not_awaited()
    monkeypatch.setattr(service, "_watchdog_health", AsyncMock(return_value=(True, "ok")))
    if wait_for == "cooldown":
        assert await service.control_battery(now + dt.timedelta(seconds=19)) == result
        apply.assert_not_awaited()
    retry = await service.control_battery(now + dt.timedelta(seconds=30))
    if wait_for == "replan_local":
        assert retry["result"] == "local_steady"
        apply.assert_not_awaited()
        return
    assert retry["result"] == "active"
    apply.assert_awaited_once()
    with service.store.session() as session:
        action = session.scalars(select(BatteryActionRow)).one()
        assert action.source_run_id == ("run-2" if wait_for == "replan_charge" else "run-1")


@pytest.mark.parametrize("house,pv,stale,authorized", [
    (5.0, 0.0, False, True),
    (12.0, 0.0, False, True),  # Admit the bounded command, not the unbounded request.
    (14.0, 0.0, False, False),
    (5.0, None, False, False),
    (5.0, 0.0, True, False),
])
async def test_charge_admission_uses_independent_live_bounds(
    monkeypatch, house, pv, stale, authorized,
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token",
                site_import_limit_kw=14.0, inverter_limit_kw=6.6)
    service = _service(Settings.model_construct(**base))
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    _seed_plan(service, now, grid_to_battery=1.0)
    with service.store.session() as session:
        session.add(Price(
            interval_start=now.replace(minute=0), buy_gross=0.2,
            full_price=0.2, sell_gross=0.1, source="api",
        ))
        session.add(Telemetry(
            ts=now - dt.timedelta(minutes=10) if stale else now,
            soc_pct=40.0, batt_charge_kw=0.0, batt_discharge_kw=0.0,
            pv_kw=pv, load_kw=house, grid_import_kw=house, grid_export_kw=0.0,
            ems_mode="Maximum Self Consumption", stale=stale,
        ))

    async def healthy_watchdog(_now):
        return True, "ok"

    monkeypatch.setattr(service, "_watchdog_health", healthy_watchdog)
    intent, run_id, interval_start, age = service.build_battery_control_intent(now)
    report, _ = await service._evaluate_battery_authorization(
        intent, now=now, interval_start=interval_start, plan_age=age,
        lease_held=True, shadow=False, source_run_id=run_id,
    )
    assert report.control_authorized is authorized


@pytest.mark.parametrize(
    "kind,battery_kw,grid_import_kw,grid_export_kw,state_age_seconds,"
    "frozen_grid_entity,expected_reason",
    [
        (ActionKind.EXPORT, -2.0, 0.5, 1.0, 0, None, "monitor_grid_flow_invalid"),
        (ActionKind.EXPORT, -4.5, 0.0, 4.013, 0, None, "monitor_grid_flow_invalid"),
        (ActionKind.EXPORT, -4.5, 0.0, 3.95, 0, None, None),
        (ActionKind.GRID_CHARGE, 2.0, 2.4, 0.0, 121, None, "monitor_telemetry_stale"),
        (
            ActionKind.GRID_CHARGE,
            2.0,
            2.4,
            0.0,
            0,
            ENTITY_GRID_IMPORT_POWER,
            "monitor_grid_flow_invalid",
        ),
        (
            ActionKind.EXPORT,
            -2.0,
            0.0,
            1.5,
            0,
            ENTITY_GRID_EXPORT_POWER,
            "monitor_grid_flow_invalid",
        ),
        (ActionKind.GRID_CHARGE, 2.0, 2.4, 0.0, 0, ENTITY_GRID_EXPORT_POWER, None),
        (ActionKind.EXPORT, -2.0, 0.0, 1.5, 0, ENTITY_GRID_IMPORT_POWER, None),
    ],
)
async def test_active_monitor_restores_local_on_invalid_or_stale_grid_evidence(
    monkeypatch,
    kind: ActionKind,
    battery_kw: float,
    grid_import_kw: float,
    grid_export_kw: float,
    state_age_seconds: int,
    frozen_grid_entity: str | None,
    expected_reason: str | None,
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token",
                site_export_limit_kw=4.0, export_operating_margin_pct=3.0)
    settings = Settings.model_construct(**base)
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    action_id = _seed_active_action(service, now, kind=kind)
    state_at = now - dt.timedelta(seconds=state_age_seconds)

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get_states(self, entity_ids):
            selected_mode = (
                SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST
                if kind is ActionKind.GRID_CHARGE
                else settings.battery_control_export_command_mode
            )
            values = {
                ENTITY_BATTERY_POWER: str(battery_kw),
                ENTITY_GRID_IMPORT_POWER: str(grid_import_kw),
                ENTITY_GRID_EXPORT_POWER: str(grid_export_kw),
                ENTITY_PV_POWER: "0",
                ENTITY_CONSUMED_POWER: "0.3",
                ENTITY_SOC: "50",
                ENTITY_EMS_MODE: "Remote EMS",
                settings.battery_control_remote_ems_switch_entity: "on",
                settings.battery_control_mode_select_entity: selected_mode,
            }
            return {
                entity_id: _state(
                    entity_id,
                    values[entity_id],
                    now - dt.timedelta(seconds=121)
                    if entity_id == frozen_grid_entity
                    else state_at,
                )
                for entity_id in entity_ids if entity_id in values
            }

    class VerifiedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True,
                    entity_readback={"remote_ems": "off"},
                    failure_reason=None,
                )
            )

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedController
    )

    result = await service.control_battery(now)

    if expected_reason is None:
        assert result["result"] == "active"
        with service.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            assert action.status == ActionStatus.ACTIVE.value
        return

    assert result["result"] == "failed"
    assert result["reason"] == expected_reason
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        assert action.status == ActionStatus.FAILED.value
        assert action.failure_reason == expected_reason
        if expected_reason == "monitor_grid_flow_invalid":
            state = session.get(ControllerStateRow, "current")
            assert state.lockout_reason == "monitor_grid_flow_invalid"
            assert state.lockout_until is not None
            monitor = session.scalar(
                select(BatteryCommandEvent).where(
                    BatteryCommandEvent.action_id == action_id,
                    BatteryCommandEvent.phase == "MONITOR",
                )
            )
            assert monitor is not None
            evidence = json.loads(monitor.physical_json)
            assert evidence["snapshot"]["grid_import_kw"] == grid_import_kw
            assert evidence["snapshot"]["grid_export_kw"] == grid_export_kw
            assert evidence["predicate"]["flow_invalid"] is True
            assert evidence["predicate"]["pv_saturation"] is False
            assert evidence["predicate"]["unsafe_grid_flow"] is True
            if frozen_grid_entity is not None:
                assert evidence["predicate"]["grid_telemetry_fresh"] is False
                assert evidence["predicate"]["battery_effect_missing"] is False
                assert evidence["predicate"]["meter_effect_missing"] is False


async def test_active_monitor_cancels_export_absorbed_by_site_load(monkeypatch) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    settings = Settings.model_construct(**base)
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    action_id = _seed_active_action(service, now, kind=ActionKind.EXPORT)

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get_states(self, entity_ids):
            values = {
                ENTITY_BATTERY_POWER: "-2.0",
                ENTITY_CONSUMED_POWER: "3.0",
                ENTITY_GRID_IMPORT_POWER: "0.5",
                ENTITY_GRID_EXPORT_POWER: "0",
                ENTITY_PV_POWER: "1.0",
                ENTITY_SOC: "50",
                ENTITY_EMS_MODE: "Remote EMS",
                settings.battery_control_remote_ems_switch_entity: "on",
                settings.battery_control_mode_select_entity: (
                    settings.battery_control_export_command_mode
                ),
            }
            return {
                entity_id: _state(entity_id, values[entity_id], now)
                for entity_id in entity_ids if entity_id in values
            }

    class VerifiedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True,
                    entity_readback={"remote_ems": "off"},
                    failure_reason=None,
                )
            )

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedController
    )

    result = await service.control_battery(now)

    assert result["result"] == "cancelled"
    assert result["reason"] == "export_absorbed_by_site_load"
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        state = session.get(ControllerStateRow, "current")
        monitor = session.scalar(
            select(BatteryCommandEvent).where(
                BatteryCommandEvent.action_id == action_id,
                BatteryCommandEvent.phase == "MONITOR",
            )
        )
        assert action.status == ActionStatus.CANCELLED.value
        assert action.failure_reason is None
        assert state.lockout_reason is None
        assert monitor.reason == "export_absorbed_by_site_load"
        evidence = json.loads(monitor.physical_json)
        assert evidence["predicate"]["export_absorbed_by_load"] is True
        assert evidence["predicate"]["unsafe_grid_flow"] is False


@pytest.mark.parametrize("house_load_kw", [0.0, 3.0])
async def test_active_monitor_cancels_pv_saturation_without_lockout(
    monkeypatch, house_load_kw,
) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    settings = Settings.model_construct(**base)
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    action_id = _seed_active_action(service, now, kind=ActionKind.EXPORT)
    saturated_export_kw = (
        service.effective_capabilities.grid_export_limit_kw
        - settings.battery_control_deadband_kw / 2
        - house_load_kw
    )

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get_states(self, entity_ids):
            values = {
                ENTITY_BATTERY_POWER: "-0.1",
                ENTITY_CONSUMED_POWER: str(house_load_kw),
                ENTITY_GRID_IMPORT_POWER: "0",
                ENTITY_GRID_EXPORT_POWER: str(saturated_export_kw),
                ENTITY_PV_POWER: "6.5",
                ENTITY_SOC: "50",
                ENTITY_EMS_MODE: "Remote EMS",
                settings.battery_control_remote_ems_switch_entity: "on",
                settings.battery_control_mode_select_entity: (
                    settings.battery_control_export_pv_command_mode
                ),
            }
            return {
                entity_id: _state(entity_id, values[entity_id], now)
                for entity_id in entity_ids if entity_id in values
            }

    class VerifiedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True,
                    entity_readback={"remote_ems": "off"},
                    failure_reason=None,
                )
            )

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedController
    )

    result = await service.control_battery(now)

    assert result["result"] == "cancelled"
    assert result["reason"] == "site_export_headroom_exhausted"
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        state = session.get(ControllerStateRow, "current")
        monitor = session.scalar(
            select(BatteryCommandEvent).where(
                BatteryCommandEvent.action_id == action_id,
                BatteryCommandEvent.phase == "MONITOR",
            )
        )
        assert action.status == ActionStatus.CANCELLED.value
        assert action.failure_reason is None
        assert state.lockout_reason is None
        assert state.lockout_until is None
        assert monitor is not None
        assert monitor.reason == "site_export_headroom_exhausted"
        evidence = json.loads(monitor.physical_json)
        sampled_at = dt.datetime.fromisoformat(evidence["snapshot"].pop("sampled_at"))
        assert sampled_at >= now
        sources = evidence["snapshot"].pop("entities")
        assert sources[ENTITY_BATTERY_POWER]["last_updated"] == now.isoformat()
        assert evidence["snapshot"] == {
            "charge_limit_kw": None,
            "discharge_limit_kw": None,
            "charge_cutoff_pct": None,
            "discharge_cutoff_pct": None,
            "cutoff_soc_pct": 15.0,
            "raw_power_balance_residual_kw": pytest.approx(
                -saturated_export_kw + 6.5 - house_load_kw + 0.1
            ),
            "battery_power_kw": -0.1,
            "requested_power_kw": 2.0,
            "load_kw": house_load_kw,
            "backup_soc_pct": None,
            "command_mode": settings.battery_control_export_pv_command_mode,
            "ems_mode": "Remote EMS",
            "grid_export_kw": saturated_export_kw,
            "grid_import_kw": 0.0,
            "pv_power_kw": 6.5,
            "remote_ems_switch": "on",
            "soc_pct": 50.0,
        }
        assert evidence["predicate"] == {
            "battery_effect_missing": True,
            "deadband_kw": settings.battery_control_deadband_kw,
            "economic_exit": True,
            "economic_grace_pending": False,
            "export_absorbed_by_load": False,
            "flow_invalid": True,
            "grid_telemetry_fresh": True,
            "kind": ActionKind.EXPORT.value,
            "meter_effect_missing": False,
            "minimum_meter_effect_kw": (
                settings.battery_control_min_actionable_meter_effect_kw
            ),
            "opposite_grid_flow": False,
            "pv_export_mode": True,
            "pv_saturation": True,
            "relevant_battery_power_kw": 0.1,
            "saturation_telemetry_fresh": True,
            "site_limit_exceeded": False,
            "site_limit_kw": service.effective_capabilities.grid_export_limit_kw,
            "unsafe_grid_flow": False,
        }


async def test_active_monitor_uses_soc_margin_as_completion_boundary(monkeypatch) -> None:
    base = _settings().model_dump()
    base.update(mode="control", battery_control_enabled=True, ha_token="token")
    settings = Settings.model_construct(**base)
    service = _service(settings)
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)

    class FakeHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get_states(self, entity_ids):
            values = {
                ENTITY_BATTERY_POWER: "2.0",
                ENTITY_GRID_IMPORT_POWER: "2.4",
                ENTITY_GRID_EXPORT_POWER: "0",
                ENTITY_PV_POWER: "0",
                ENTITY_CONSUMED_POWER: "0.3",
                ENTITY_SOC: "99.5",
                ENTITY_EMS_MODE: "Remote EMS",
                settings.battery_control_remote_ems_switch_entity: "on",
                settings.battery_control_mode_select_entity: (
                    SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST
                ),
            }
            return {
                entity_id: _state(entity_id, values[entity_id], now)
                for entity_id in entity_ids if entity_id in values
            }

    class VerifiedController:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def fallback(self, *args, **kwargs):
            return _controller_outcome(
                control=SimpleNamespace(
                    physical_verified=True,
                    entity_readback={"remote_ems": "off"},
                    failure_reason=None,
                )
            )

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", FakeHa)
    monkeypatch.setattr(
        "energy_optimizer.sigenergy_control.SigenergyController", VerifiedController
    )

    result = await service.control_battery(now)

    assert result["result"] == "completed"
    assert result["reason"] == "charge_soc_cutoff"
