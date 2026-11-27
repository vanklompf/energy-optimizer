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
