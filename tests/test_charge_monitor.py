import asyncio
import datetime as dt
import json
from dataclasses import replace

import pytest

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
from energy_optimizer.store import BatteryActionRow
from test_battery_control_loop import _seed_active_action, _service, _settings, _state


@pytest.mark.parametrize("reported", [True, False])
async def test_active_dark_legacy_accepts_pinned_zero_pv(monkeypatch, reported):
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    s = _settings()
    service = _service(s)
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)
    values = {
        ENTITY_BATTERY_POWER: "2",
        ENTITY_CONSUMED_POWER: "1",
        ENTITY_PV_POWER: "0",
        ENTITY_GRID_IMPORT_POWER: str(1 + 2 / s.eta_charge),
        ENTITY_GRID_EXPORT_POWER: "0",
        ENTITY_SOC: "50",
        ENTITY_EMS_MODE: "Remote EMS",
        s.battery_control_remote_ems_switch_entity: "on",
        s.battery_control_mode_select_entity: "Command Charging (Grid First)",
    }

    class Ha:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_states(self, entities):
            return {
                key: replace(
                    _state(key, values[key], now - dt.timedelta(hours=4)),
                    last_reported=now if reported else None,
                ) if key == ENTITY_PV_POWER else _state(key, values[key], now)
                for key in entities if key in values
            }

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    result = await service._resume_action(action_id, now, asyncio.Event())
    assert result["result"] == "active"
    with service.store.session() as session:
        assert session.get(BatteryActionRow, action_id).status == "ACTIVE"


async def test_monitor_accepts_only_exact_persisted_pv_first(monkeypatch):
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    s = _settings(
        battery_control_charge_strategy="pv_first", battery_control_pv_first_verified=True
    )
    service = _service(s)
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        action.intent_json = json.dumps({"charge_mode": "Command Charging (PV First)"})
    values = {
        ENTITY_BATTERY_POWER: "2",
        ENTITY_CONSUMED_POWER: "1",
        ENTITY_PV_POWER: "1",
        ENTITY_GRID_IMPORT_POWER: str(2 / s.eta_charge),
        ENTITY_GRID_EXPORT_POWER: "0",
        ENTITY_SOC: "50",
        ENTITY_EMS_MODE: "Remote EMS",
        s.battery_control_remote_ems_switch_entity: "on",
        s.battery_control_mode_select_entity: "Command Charging (PV First)",
    }
    stale_entity = None

    class Ha:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_states(self, entities):
            return {
                key: _state(
                    key,
                    values[key],
                    now - dt.timedelta(seconds=121) if key == stale_entity else now,
                )
                for key in entities
                if key in values
            }

    restored = []

    async def restore(*args):
        restored.append(args)
        return {"result": "restored"}

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr(service, "_restore_action", restore)
    await service._resume_action(action_id, now, asyncio.Event())
    assert restored == []
    values[s.battery_control_mode_select_entity] = "Command Charging (Grid First)"
    await service._monitor_action(action_id, now, asyncio.Event())
    assert restored[-1][2] == "controller_state_changed"
    restored.clear()
    values[s.battery_control_mode_select_entity] = "Command Charging (PV First)"
    values[ENTITY_PV_POWER] = "3.12"
    values[ENTITY_GRID_IMPORT_POWER] = "0"
    await service._monitor_action(action_id, now, asyncio.Event())
    assert restored[-1][2] == "solar_now_sufficient"
    restored.clear()
    stale_entity = ENTITY_GRID_IMPORT_POWER
    await service._monitor_action(action_id, now, asyncio.Event())
    assert restored[-1][2] == "charge_sources_stale_or_missing"


async def test_monitor_uses_native_reports_for_unchanged_powers(monkeypatch):
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    service = _service()
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)
    values = {
        ENTITY_BATTERY_POWER: "2", ENTITY_CONSUMED_POWER: "1", ENTITY_PV_POWER: "0",
        ENTITY_GRID_IMPORT_POWER: str(1 + 2 / service.settings.eta_charge),
        ENTITY_GRID_EXPORT_POWER: "0", ENTITY_SOC: "50", ENTITY_EMS_MODE: "Remote EMS",
        service.settings.battery_control_remote_ems_switch_entity: "on",
        service.settings.battery_control_mode_select_entity: "Command Charging (Grid First)",
    }

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            return {entity: replace(
                _state(entity, values[entity], now-dt.timedelta(hours=1)), last_reported=now,
            ) for entity in entities if entity in values}

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    result = await service._monitor_action(action_id, now, asyncio.Event())
    assert result["result"] == "active"
