import asyncio
import datetime as dt
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind, ActionStatus
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
)
from energy_optimizer.store import BatteryActionRow, BatteryCommandEvent
from test_battery_control_loop import _seed_active_action, _service, _settings, _state


@pytest.mark.parametrize("reported", [True, False])
async def test_active_dark_legacy_accepts_pinned_zero_pv(monkeypatch, reported):
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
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
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    s = _settings(
        battery_control_charge_strategy="pv_first"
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
    with service.store.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
        ).order_by(BatteryCommandEvent.created_at.desc()))
        snapshot = json.loads(event.physical_json)["snapshot"]
        assert snapshot["pv_first_charge"]["modeled_balance_residual_kw"] == pytest.approx(0)
    # Mixed-source operation retains the normal higher target, not a 4.5 kW cap.
    with service.store.session() as session:
        session.get(BatteryActionRow, action_id).requested_power_kw = 6
    values[ENTITY_BATTERY_POWER] = "6"
    values[ENTITY_GRID_IMPORT_POWER] = str(6 / s.eta_charge)
    await service._monitor_action(action_id, now, asyncio.Event())
    assert restored == []
    with service.store.session() as session:
        session.get(BatteryActionRow, action_id).requested_power_kw = 2
    values[ENTITY_BATTERY_POWER] = "2"
    values[ENTITY_GRID_IMPORT_POWER] = str(2 / s.eta_charge)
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

    # Read-only diagnostics must not become a new control gate.
    stale_entity = None
    values[ENTITY_PV_POWER] = "1"
    values[ENTITY_GRID_IMPORT_POWER] = str(2 / s.eta_charge)

    def broken_observation(*args):
        raise RuntimeError("diagnostic unavailable")

    restored.clear()
    monkeypatch.setattr(
        "energy_optimizer.battery_loop.pv_first_charge_observation", broken_observation,
    )
    await service._monitor_action(action_id, now, asyncio.Event())
    assert restored == []


async def test_monitor_uses_native_reports_for_unchanged_powers(monkeypatch):
    now = dt.datetime(2026, 9, 26, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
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


@pytest.mark.parametrize(("followup", "expected_restore"), [
    ("balanced", None),
    ("persistent", (ActionStatus.FAILED, "charge_source_inconsistent")),
    ("cached", (ActionStatus.FAILED, "charge_source_inconsistent")),
    ("late", (ActionStatus.FAILED, "charge_source_inconsistent")),
    ("unsafe", (ActionStatus.FAILED, "charge_grid_flow_unsafe")),
    ("boundary", (ActionStatus.COMPLETED, "interval_expired")),
])
async def test_pv_first_source_mismatch_waits_one_monitor(monkeypatch, followup, expected_restore):
    initial_at = dt.datetime(2026, 11, 29, 11, 26, 23, tzinfo=dt.UTC)
    now = initial_at
    service = _service(_settings(battery_control_charge_strategy="pv_first"))
    settings = service.settings
    mode = "Command Charging (PV First)"
    action_id = _seed_active_action(
        service, now, kind=ActionKind.GRID_CHARGE, requested_power_kw=6.261,
    )
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        action.intent_json = json.dumps({"charge_mode": mode})
        action.target_energy_kwh = 1.5
    values = {
        ENTITY_BATTERY_POWER: "6.258",
        ENTITY_CONSUMED_POWER: "1.688",
        ENTITY_GRID_IMPORT_POWER: "5.674",
        ENTITY_GRID_EXPORT_POWER: "0",
        ENTITY_PV_POWER: "2.259",
        ENTITY_SOC: "27.0",
        ENTITY_EMS_MODE: "Remote EMS",
        settings.battery_control_remote_ems_switch_entity: "on",
        settings.battery_control_mode_select_entity: mode,
    }
    reports_at = now
    reads = 0
    restored = []

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            nonlocal reads
            reads += 1
            return {key: _state(key, values[key], reports_at) for key in entities if key in values}

    async def restore(action_id, status, reason, lease_lost):
        restored.append((status, reason))
        return {"result": status.value.lower()}

    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr(service, "_restore_action", restore)
    assert (await service._resume_action(action_id, now, asyncio.Event()))["result"] == "active"

    now += dt.timedelta(seconds=30)
    reports_at = now
    values.update({
        ENTITY_BATTERY_POWER: "6.255",
        ENTITY_CONSUMED_POWER: "0.311",
        ENTITY_GRID_IMPORT_POWER: "5.610",
        ENTITY_PV_POWER: "2.232",
    })
    assert (await service._resume_action(action_id, now, asyncio.Event()))["result"] == "active"
    assert not restored
    assert reads == 2

    now += dt.timedelta(seconds=33 if followup == "late" else 30)
    if followup != "cached":
        reports_at = now
    if followup == "boundary":
        with service.store.session() as session:
            session.get(BatteryActionRow, action_id).interval_end = now
    elif followup == "unsafe":
        values[ENTITY_GRID_EXPORT_POWER] = "1"
    elif followup != "persistent":
        values[ENTITY_GRID_IMPORT_POWER] = "4.34"

    result = await service._resume_action(action_id, now, asyncio.Event())
    assert restored == ([] if expected_restore is None else [expected_restore])
    assert reads == (2 if followup == "boundary" else 3)
    with service.store.session() as session:
        reasons = list(session.scalars(select(BatteryCommandEvent.reason).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
        ).order_by(BatteryCommandEvent.created_at)))
    assert reasons[:2] == ["active_monitor_ok", "charge_source_confirmation_pending"]
    if expected_restore is None:
        assert result["result"] == "active"
        assert reasons[-1] == "charge_source_confirmed"
