"""Economic shortfalls end the slot, not an hour of otherwise healthy control."""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
)
from energy_optimizer.store import BatteryActionRow, BatteryCommandEvent, ControllerStateRow
from test_battery_control_loop import (
    _controller_outcome,
    _seed_active_action,
    _service,
    _settings,
    _state,
)


@pytest.mark.parametrize("kind,battery_kw,meter_kw", [
    (ActionKind.EXPORT, -0.119, 0.7),
    (ActionKind.GRID_CHARGE, 0.119, 0.7),
    (ActionKind.EXPORT, -2.0, 0.467),
    (ActionKind.GRID_CHARGE, 0.47, 0.467),
])
@pytest.mark.parametrize("outcome", ["persists", "recovers", "fault", "timeout", "restore_fails"])
async def test_marginal_effect_grace_and_fault_priority(
    monkeypatch, kind, battery_kw, meter_kw, outcome,
):
    service = _service()
    s = service.settings
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    report_at = now
    action_id = _seed_active_action(service, now, kind=kind)
    values = {
        ENTITY_BATTERY_POWER: str(battery_kw), ENTITY_CONSUMED_POWER: "0.3",
        ENTITY_GRID_IMPORT_POWER: str(meter_kw if kind is ActionKind.GRID_CHARGE else 0),
        ENTITY_GRID_EXPORT_POWER: str(meter_kw if kind is ActionKind.EXPORT else 0),
        ENTITY_PV_POWER: "0", ENTITY_SOC: "50", ENTITY_EMS_MODE: "Remote EMS",
        s.battery_control_remote_ems_switch_entity: "on",
        s.battery_control_mode_select_entity: (
            "Command Charging (Grid First)" if kind is ActionKind.GRID_CHARGE
            else s.battery_control_export_command_mode
        ),
    }

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            return {key: _state(key, values[key], report_at) for key in entities if key in values}

    class Controller:
        def __init__(self, *args, **kwargs): pass
        async def fallback(self, *args, **kwargs):
            return _controller_outcome(control=SimpleNamespace(
                physical_verified=outcome != "restore_fails", entity_readback={},
                failure_reason="timeout" if outcome == "restore_fails" else None,
            ))

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr("energy_optimizer.sigenergy_control.SigenergyController", Controller)
    for _ in range(2):  # Polling the same report does not count as persistence.
        result = await service._monitor_action(action_id, now, asyncio.Event())
        assert result["result"] == "active"

    if outcome == "timeout":
        now += dt.timedelta(seconds=61)  # No indefinite grace on an unchanged report.
    else:
        now += dt.timedelta(seconds=30)
        report_at = now
    if outcome == "recovers":
        values[ENTITY_BATTERY_POWER] = "2" if kind is ActionKind.GRID_CHARGE else "-2"
        values[ENTITY_GRID_IMPORT_POWER if kind is ActionKind.GRID_CHARGE
               else ENTITY_GRID_EXPORT_POWER] = "2.4" if kind is ActionKind.GRID_CHARGE else "1.5"
    elif outcome == "fault":
        values[ENTITY_BATTERY_POWER] = "0"

    result = await service._monitor_action(action_id, now, asyncio.Event())
    expected = ("active" if outcome == "recovers" else "failed" if outcome == "fault"
                else "recovery_required" if outcome == "restore_fails" else "cancelled")
    assert result["result"] == expected
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        state = session.scalar(select(ControllerStateRow))
        assert action.status == expected.upper()
        if outcome == "fault":
            assert state.lockout_until is not None
        elif outcome == "restore_fails":
            assert state.state == "RECOVERY_REQUIRED"
            assert action.restore_terminal_status == "CANCELLED"
        else:
            assert state is None or state.lockout_until is None
            assert action.failure_reason is None
    if outcome == "recovers":
        assert service._battery_economic_shortfall is None


@pytest.mark.parametrize("command,power,load,expected", [
    (5.125, 0.139, 0.2, "failed"),  # 7 November: residual power is above deadband.
    (4.550, 0.488, 0.3, "failed"),  # 4 November: not maintained command tracking.
    (2.301, 0.0, 0.16, "failed"),
    (2.0, 2.0, 1.8, "cancelled"),  # Genuine absorption with maintained response.
])
async def test_export_response_loss_is_not_household_absorption(
    monkeypatch, command, power, load, expected,
):
    service = _service()
    s = service.settings
    now = dt.datetime(2026, 11, 7, 17, 59, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    action_id = _seed_active_action(
        service, now, kind=ActionKind.EXPORT, requested_power_kw=command,
    )
    with service.store.session() as session:
        session.get(BatteryActionRow, action_id).cutoff_soc_pct = 10
    values = {
        ENTITY_BATTERY_POWER: str(-power), ENTITY_CONSUMED_POWER: str(load),
        ENTITY_GRID_IMPORT_POWER: "0.149" if expected == "failed" else "0",
        ENTITY_GRID_EXPORT_POWER: "0", ENTITY_PV_POWER: "0", ENTITY_SOC: "15",
        ENTITY_EMS_MODE: "Remote EMS", s.battery_control_remote_ems_switch_entity: "on",
        s.battery_control_mode_select_entity: s.battery_control_export_command_mode,
    }

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            return {key: _state(key, values[key], now) for key in entities if key in values}

    class Controller:
        def __init__(self, *args, **kwargs): pass
        async def fallback(self, *args, **kwargs):
            return _controller_outcome(control=SimpleNamespace(
                physical_verified=True, entity_readback={}, failure_reason=None,
            ))

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr("energy_optimizer.sigenergy_control.SigenergyController", Controller)
    assert (await service._monitor_action(action_id, now, asyncio.Event()))["result"] == expected
    with service.store.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
        ))
        assert event.reason == ("export_command_response_lost" if expected == "failed"
                                else "export_absorbed_by_site_load")
        evidence = json.loads(event.physical_json)
        assert evidence["snapshot"]["load_kw"] == load
        assert evidence["snapshot"]["requested_power_kw"] == command


@pytest.mark.parametrize("scenario,expected,reason", [
    ("near_full", "cancelled", "charge_near_full_response_ended"),
    ("threshold", "cancelled", "charge_near_full_response_ended"),
    ("below_threshold", "failed", "monitor_grid_flow_invalid"),
    ("still_charging", "active", "active_monitor_ok"),
    ("import_not_low", "failed", "monitor_grid_flow_invalid"),
    ("future_soc", "failed", "monitor_grid_flow_invalid"),
    ("stale_soc", "failed", "monitor_soc_stale"),
    ("stale_grid", "failed", "charge_sources_stale_or_missing"),
    ("wrong_direction", "failed", "charge_power_outside_bound"),
    ("unexpected_export", "failed", "charge_grid_flow_unsafe"),
    ("source_mismatch", "failed", "charge_source_inconsistent"),
    ("restore_fails", "recovery_required", "charge_near_full_response_ended"),
])
async def test_near_full_charge_response_loss(monkeypatch, scenario, expected, reason):
    now = dt.datetime(2026, 11, 27, 4, 47, tzinfo=dt.UTC)
    service = _service(_settings(
        battery_control_charge_strategy="pv_first",
        battery_control_pv_first_verified=True,
        battery_control_pv_first_night_verified=True,
    ))
    s = service.settings
    action_id = _seed_active_action(
        service, now, kind=ActionKind.GRID_CHARGE, requested_power_kw=1.735,
    )
    mode = "Command Charging (PV First)"
    with service.store.session() as session:
        session.get(BatteryActionRow, action_id).intent_json = json.dumps({"charge_mode": mode})
    values = {
        ENTITY_BATTERY_POWER: "-0.002", ENTITY_CONSUMED_POWER: "0.120",
        ENTITY_GRID_IMPORT_POWER: "0.217", ENTITY_GRID_EXPORT_POWER: "0",
        ENTITY_PV_POWER: "0", ENTITY_SOC: "97.8", ENTITY_EMS_MODE: "Remote EMS",
        s.battery_control_remote_ems_switch_entity: "on",
        s.battery_control_mode_select_entity: mode,
    }
    report_times = {}
    if scenario == "threshold":
        values[ENTITY_SOC] = "95"
    elif scenario == "below_threshold":
        values[ENTITY_SOC] = "94.9"
    elif scenario == "still_charging":
        values.update({ENTITY_BATTERY_POWER: "0.780", ENTITY_GRID_IMPORT_POWER: "1.014"})
    elif scenario == "import_not_low":
        values[ENTITY_GRID_IMPORT_POWER] = "0.5"
    elif scenario == "future_soc":
        report_times[ENTITY_SOC] = now + dt.timedelta(seconds=1)
    elif scenario == "stale_soc":
        report_times[ENTITY_SOC] = now - dt.timedelta(
            seconds=s.battery_control_max_soc_age_seconds + 1,
        )
    elif scenario == "stale_grid":
        report_times[ENTITY_GRID_IMPORT_POWER] = now - dt.timedelta(
            seconds=s.battery_control_max_telemetry_age_seconds + 1,
        )
    elif scenario == "wrong_direction":
        values[ENTITY_BATTERY_POWER] = "-0.2"
    elif scenario == "unexpected_export":
        values[ENTITY_GRID_EXPORT_POWER] = "0.2"
    elif scenario == "source_mismatch":
        values[ENTITY_CONSUMED_POWER] = "1.2"

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            return {key: _state(key, values[key], report_times.get(key, now))
                    for key in entities if key in values}

    class Controller:
        def __init__(self, *args, **kwargs): pass
        async def fallback(self, *args, **kwargs):
            return _controller_outcome(control=SimpleNamespace(
                physical_verified=scenario != "restore_fails", entity_readback={},
                failure_reason="timeout" if scenario == "restore_fails" else None,
            ))

    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr("energy_optimizer.sigenergy_control.SigenergyController", Controller)
    result = await service._monitor_action(action_id, now, asyncio.Event())
    assert result["result"] == expected
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        state = session.get(ControllerStateRow, "current")
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
        ))
        assert action.status == expected.upper()
        assert event.reason == reason
        if expected == "cancelled":
            assert state.state == "LOCAL_MSC"
            assert state.last_fallback_verified
            assert state.lockout_until is None
            assert event.error_code is None
        elif expected == "failed":
            assert state.lockout_reason == reason
        elif expected == "recovery_required":
            assert state.state == "RECOVERY_REQUIRED"
            assert action.restore_terminal_status == "CANCELLED"
