"""Backup SoC is reconciled independently of the native/off-grid cutoff."""
import asyncio
import datetime as dt
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind, ActionStatus
from energy_optimizer.battery_reserve import reserve_observation
from energy_optimizer.config import Settings
from energy_optimizer.ha_client import AckResult, AckStatus
from energy_optimizer.store import BatteryActionRow, BatteryCommandEvent
from test_battery_control_loop import _seed_active_action, _service, _settings
from test_pv_export import states as pv_states
from test_sigenergy_control import (
    FakeHa,
    FakePhysical,
    _armed_ha,
    _discharge_intent,
    _discharge_settings,
    _phys,
    _state,
    _stepping_controller,
)

ENTITY = "number.sigen_plant_ess_backup_state_of_charge"


def site(**overrides):
    settings = _discharge_settings(
        battery_soc_min_pct=10, battery_control_backup_soc_entity=ENTITY, **overrides,
    )

    class Ha(FakeHa):
        async def get_state(self, entity_id):
            state = await super().get_state(entity_id)
            return replace(state, last_updated=dt.datetime.now(dt.UTC)) if state else None
        async def get_states(self, entities):
            return {entity: await self.get_state(entity) for entity in entities}

    ha = Ha(states=_armed_ha(settings).states, number_register_ack_reliable=True,
            number_ack=AckStatus.ACKNOWLEDGED)
    ha.states[ENTITY] = _state(ENTITY, "15")
    controller = _stepping_controller(ha, FakePhysical([_phys(0)]), settings, step=0.01)
    return settings, ha, controller


@pytest.mark.parametrize("value,age,reason", [
    ("10", 0, None), ("15", 0, "backup_reserve_mismatch"),
    ("0", 0, "backup_reserve_mismatch"), ("nan", 0, "backup_reserve_missing_or_invalid"),
    ("unavailable", 0, "backup_reserve_missing_or_invalid"),
    ("10", 121, "backup_reserve_stale"), ("10", -1, "backup_reserve_stale"),
])
def test_actual_reserve_readback(value, age, reason):
    settings, _, _ = site()
    now = dt.datetime.now(dt.UTC)
    state = replace(_state(ENTITY, value), last_updated=now - dt.timedelta(seconds=age))
    evidence = reserve_observation(state, settings, now)
    assert evidence["reason"] == reason
    assert evidence["verified"] is (reason is None)


async def test_reconcile_15_to_10_and_keep_offgrid_cutoff_zero():
    settings, ha, controller = site()
    assert await controller._write_configured_limits(cancel_event=None) is None
    assert ha.states[ENTITY].as_float() == 10
    assert ha.states[settings.battery_control_discharge_cutoff_entity].as_float() == 0
    assert all(not (domain == "switch" and service == "turn_on")
               for domain, service, _ in ha.calls)
    assert controller._timeline[-1]["phase"] == "backup_reserve_readback"
    assert controller._timeline[-1]["verified"] is True
    before = len(ha.calls)
    assert await controller._reconcile_backup_reserve(cancel_event=None)
    assert len(ha.calls) == before  # No rewrite when already aligned.


@pytest.mark.parametrize("ack", [AckStatus.ACKNOWLEDGED, AckStatus.UNACKNOWLEDGED])
async def test_write_ack_without_actual_reserve_change_never_verifies(monkeypatch, ack):
    _, ha, controller = site()

    async def ignore(entity, value, **kwargs):
        return AckResult(ack, entity, value, value)

    monkeypatch.setattr(ha, "set_number", ignore)
    assert not await controller._reconcile_backup_reserve(cancel_event=None)
    assert ha.states[ENTITY].as_float() == 15


async def test_reserve_never_changed_while_remote_ems_is_on():
    settings, ha, controller = site()
    ha.states[settings.battery_control_remote_ems_switch_entity] = _state("switch.remote", "on")
    assert not await controller._reconcile_backup_reserve(cancel_event=None)
    assert ha.calls == []


async def test_off_is_first_even_when_backup_entity_is_missing():
    settings, ha, controller = site()
    del ha.states[ENTITY]
    ha.number_register_ack_reliable = False
    result = await controller.fallback("test_missing_reserve")
    assert ha.calls[0] == ("switch", "turn_off", {
        "entity_id": settings.battery_control_remote_ems_switch_entity,
    })
    assert not result.control.physical_verified
    assert "backup_reserve_unverified" in result.control.failure_reason
    assert not any(service == "turn_on" for _, service, _ in ha.calls)


async def test_failed_reserve_reconciliation_cannot_enable_remote_ems(monkeypatch):
    _, ha, controller = site(battery_export_enabled=True)
    original = ha.set_number

    async def ignore_backup(entity, value, **kwargs):
        if entity == ENTITY:
            return AckResult(AckStatus.ACKNOWLEDGED, entity, value, value)
        return await original(entity, value, **kwargs)

    monkeypatch.setattr(ha, "set_number", ignore_backup)
    result = await controller.apply_intent(_discharge_intent(export=True, cutoff=10))
    assert not result.control.physical_verified
    assert result.control.failure_reason == "backup_reserve_unverified"
    assert not any(service == "turn_on" for _, service, _ in ha.calls)


async def test_hung_reserve_read_cannot_wait_forever(monkeypatch):
    _, ha, controller = site()
    controller._settings = controller._settings.model_copy(update={
        "battery_control_command_timeout_seconds": 0.01,
    })

    async def hang(entity):
        await asyncio.Event().wait()

    monkeypatch.setattr(ha, "get_state", hang)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(controller._backup_reserve_verified(), 0.5)


@pytest.mark.parametrize("reserve", [10.01, 10.15])
def test_backup_reserve_requires_register_precision(reserve):
    with pytest.raises(ValueError, match="0.1% increments"):
        Settings(battery_soc_min_pct=reserve, battery_control_backup_soc_entity=ENTITY)


@pytest.mark.parametrize("value,age,reason", [
    ("10", 0, None), ("0", 0, "backup_reserve_mismatch"),
    (None, 0, "backup_reserve_missing_or_invalid"),
    ("nan", 0, "backup_reserve_missing_or_invalid"),
    ("10", 121, "backup_reserve_stale"), ("10", -1, "backup_reserve_stale"),
])
async def test_native_pv_export_monitor_verifies_backup_reserve(monkeypatch, value, age, reason):
    service = _service(_settings(
        mode="control", battery_control_enabled=True, battery_export_enabled=True,
        battery_soc_min_pct=10, battery_control_backup_soc_entity=ENTITY,
    ))
    now = dt.datetime(2026, 11, 13, 12, 5, tzinfo=dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.PV_EXPORT)
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        action.cutoff_soc_pct = 50
        action.requested_power_kw = action.target_energy_kwh = 0
    readings = pv_states(service.settings, now)
    readings[ENTITY] = (replace(_state(ENTITY, value),
                                last_updated=now - dt.timedelta(seconds=age))
                        if value is not None else None)

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            assert ENTITY in entities
            return {entity: readings.get(entity) for entity in entities}

    restore = AsyncMock(return_value={"result": "restored"})
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr(service, "_restore_action", restore)
    result = await service._monitor_action(action_id, now, asyncio.Event())
    if reason is None:
        assert result["result"] == "active"
        restore.assert_not_awaited()
    else:
        assert result["result"] == "restored"
        assert restore.await_args.args[:3] == (action_id, ActionStatus.FAILED, reason)
    with service.store.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
        ))
        evidence = json.loads(event.physical_json)["snapshot"]["backup_soc"]
        assert evidence["verified"] is (reason is None)
        assert evidence["reason"] == reason
