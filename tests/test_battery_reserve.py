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
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    AckResult,
    AckStatus,
)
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


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("value,age,reason", [
    ("10", -0.002670, None),  # Captured 23 November monitor/source ordering.
    ("10", -0.005187, None),  # Captured 25 November monitor/source ordering.
    ("10", -0.003739, None),  # Captured 26 November monitor/source ordering.
    ("10", -0.05, None),
    ("10", -0.050001, "backup_reserve_stale"),
    ("10", -1, "backup_reserve_stale"),
    ("10", 120, None),
    ("10", 120.000001, "backup_reserve_stale"),
    ("15", -0.005, "backup_reserve_mismatch"),
    ("nan", -0.005, "backup_reserve_missing_or_invalid"),
])
def test_reserve_future_tolerance_does_not_extend_stale_age(reported, value, age, reason):
    settings, _, _ = site()
    now = dt.datetime(2026, 11, 26, 3, 49, 3, tzinfo=dt.UTC)
    source = now - dt.timedelta(seconds=age)
    state = replace(
        _state(ENTITY, value),
        last_updated=now - dt.timedelta(hours=4) if reported else source,
        last_reported=source if reported else None,
    )

    evidence = reserve_observation(state, settings, now)

    assert evidence["reason"] == reason
    assert evidence["verified"] is (reason is None)
    assert evidence["source_at"] == source.isoformat()
    assert evidence["read_at"] == now.isoformat()


def test_reserve_without_source_time_still_rejects():
    settings, _, _ = site()
    state = replace(_state(ENTITY, "10"), last_updated=None, last_reported=None)
    assert reserve_observation(state, settings, dt.datetime.now(dt.UTC))["reason"] == (
        "backup_reserve_stale"
    )


@pytest.mark.parametrize("kind", list(ActionKind))
@pytest.mark.parametrize("expires_during_read", [False, True])
async def test_monitor_uses_completed_read_clock_not_earlier_cycle_time(
    monkeypatch, kind, expires_during_read,
):
    service = _service(_settings(
        mode="control", battery_control_enabled=True,
        battery_soc_min_pct=10, battery_control_backup_soc_entity=ENTITY,
    ))
    now = dt.datetime(2026, 11, 26, 12, 5, tzinfo=dt.UTC)
    if expires_during_read:
        now = now.replace(minute=14, second=59, microsecond=900000)
    action_id = _seed_active_action(service, now, kind=kind)
    # Work before acquisition already consumed 200 ms. The HA read adds 10 ms.
    clock = [now + dt.timedelta(milliseconds=200)]
    completed_at = clock[0] + dt.timedelta(milliseconds=10)
    s = service.settings
    readings = pv_states(s, completed_at)
    readings[ENTITY] = replace(_state(ENTITY, "10"), last_reported=completed_at)
    if kind is ActionKind.PV_EXPORT:
        with service.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            action.cutoff_soc_pct = 50
            action.requested_power_kw = action.target_energy_kwh = 0
    else:
        charging = kind is ActionKind.GRID_CHARGE
        values = {
            ENTITY_BATTERY_POWER: "2" if charging else "-2",
            ENTITY_PV_POWER: "0",
            ENTITY_GRID_IMPORT_POWER: str(0.1 + 2 / s.eta_charge) if charging else "0",
            ENTITY_GRID_EXPORT_POWER: "0" if charging else str(2 * s.eta_discharge - 0.1),
            ENTITY_EMS_MODE: "Remote EMS", s.battery_control_remote_ems_switch_entity: "on",
            s.battery_control_mode_select_entity: (
                "Command Charging (Grid First)" if charging
                else s.battery_control_export_command_mode
            ),
        }
        readings.update({entity: replace(readings[entity], state=value)
                         for entity, value in values.items()})

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            clock[0] = completed_at
            return {entity: readings.get(entity) for entity in entities}

    restore = AsyncMock(return_value={"result": "restored"})
    finish = AsyncMock(return_value={"result": "expired"})
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: clock[0])
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr(service, "_restore_action", restore)
    monkeypatch.setattr(service, "_finish_expired_action", finish)

    result = await service._monitor_action(action_id, now, asyncio.Event())

    restore.assert_not_awaited()
    if expires_during_read:
        assert result["result"] == "expired"
        finish.assert_awaited_once()
        assert finish.await_args.args[1] == completed_at
        return
    assert result["result"] == "active"
    finish.assert_not_awaited()
    with service.store.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
        ))
        snapshot = json.loads(event.physical_json)["snapshot"]
        assert snapshot["sampled_at"] == completed_at.isoformat()
        if kind is ActionKind.PV_EXPORT:
            assert snapshot["backup_soc"]["read_at"] == completed_at.isoformat()
            assert snapshot["backup_soc"]["verified"] is True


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
    ("10", -0.005, None), ("10", -0.05, None),
    ("10", -0.050001, "backup_reserve_stale"),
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
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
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
