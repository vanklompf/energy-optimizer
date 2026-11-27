"""Review regressions through the scheduler and real OFF-only fallback transaction."""
import datetime as dt
from dataclasses import replace

import pytest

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
from energy_optimizer.store import BatteryActionRow
from ha_emulator import EmulatedHa
from test_battery_control_loop import _seed_active_action, _service, _settings, _state


def _plant(monkeypatch, settings, now):
    s = settings

    class Plant(EmulatedHa):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_states(self, entity_ids):
            # Fresh, independently sampled powers during the restore verification.
            if self.calls:
                for key in (ENTITY_BATTERY_POWER, ENTITY_GRID_IMPORT_POWER):
                    self.states[key] = replace(
                        self.states[key], last_updated=dt.datetime.now(dt.UTC)
                    )
            return await super().get_states(entity_ids)

        async def call_service(self, domain, service, data):
            await super().call_service(domain, service, data)
            if domain == "select" and data.get("option") == "Standby":
                self.states[ENTITY_BATTERY_POWER] = _state(ENTITY_BATTERY_POWER, "0", now)
            if domain == "switch" and service == "turn_off":
                self.states[ENTITY_EMS_MODE] = _state(
                    ENTITY_EMS_MODE, "Maximum Self Consumption", now
                )

    values = {
        ENTITY_BATTERY_POWER: "2", ENTITY_CONSUMED_POWER: "1", ENTITY_PV_POWER: "0",
        ENTITY_GRID_IMPORT_POWER: str(1 + 2 / s.eta_charge), ENTITY_GRID_EXPORT_POWER: "0",
        ENTITY_SOC: "50", ENTITY_EMS_MODE: "Remote EMS",
        s.battery_control_remote_ems_switch_entity: "on",
        s.battery_control_mode_select_entity: "Command Charging (Grid First)",
    }
    plant = Plant(states={k: _state(k, v, now) for k, v in values.items()},
                  number_register_ack_reliable=True)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", lambda *a, **kw: plant)
    return plant


def _restore_calls(s):
    return [
        ("switch", "turn_off", {"entity_id": s.battery_control_remote_ems_switch_entity}),
        ("select", "select_option", {
            "entity_id": s.battery_control_mode_select_entity, "option": "Standby",
        }),
        *[("number", "set_value", {"entity_id": entity, "value": value}) for entity, value in (
            (s.battery_control_charge_limit_entity, 8.8),
            (s.battery_control_discharge_limit_entity, 9.6),
            (s.battery_control_charge_cutoff_entity, 100.0),
            (s.battery_control_discharge_cutoff_entity, 0.0),
        )],
    ]


@pytest.mark.parametrize("payload", ["broken", "[]", "null", '{"charge_mode": []}',
                                    '{"charge_mode": 42}'])
@pytest.mark.parametrize("status", [ActionStatus.ACTIVE, ActionStatus.QUEUED])
async def test_malformed_intent_scheduler_fails_closed(monkeypatch, payload, status):
    now = dt.datetime.now(dt.UTC).replace(minute=5, second=0, microsecond=0)
    s = _settings(pv_lon=((-now.hour * 15 + 180) % 360) - 180)
    service = _service(s)
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE, status=status)
    with service.store.session() as session:
        session.get(BatteryActionRow, action_id).intent_json = payload
    plant = _plant(monkeypatch, s, now)

    async def forbidden(*args, **kwargs):
        pytest.fail("Malformed persisted intent must never enter a normal command")

    monkeypatch.setattr(service, "_start_action", forbidden)
    result = await service.control_battery(now)
    assert result["result"] in {"restored", "cancelled"}
    assert plant.calls == (_restore_calls(s) if status is ActionStatus.ACTIVE else [])
    with service.store.session() as session:
        assert session.get(BatteryActionRow, action_id).status == "CANCELLED"


@pytest.mark.parametrize("case", [
    "stale_nonzero_pv", "stale_load", "missing_load", "missing_pv", "daylight_zero",
    "pv_first_stale_zero", "fresh_reported_load", "fresh_reported_pv",
])
async def test_monitor_source_freshness_contract(monkeypatch, case):
    now = dt.datetime.now(dt.UTC).replace(minute=5, second=0, microsecond=0)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    s = _settings(pv_lon=((-now.hour * 15 + 180) % 360) - 180)
    if case == "daylight_zero":
        s.pv_lon = ((180 - now.hour * 15 + 180) % 360) - 180
    if case == "pv_first_stale_zero":
        s.battery_control_charge_strategy = "pv_first"
        s.battery_control_pv_first_verified = True
        s.battery_control_pv_first_night_verified = True
    service = _service(s)
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)
    plant = _plant(monkeypatch, s, now)
    stale = now - dt.timedelta(hours=4)
    plant.states[ENTITY_PV_POWER] = _state(ENTITY_PV_POWER, "0", stale)
    if case == "stale_nonzero_pv":
        plant.states[ENTITY_PV_POWER] = _state(ENTITY_PV_POWER, "0.001", stale)
    elif case == "stale_load":
        plant.states[ENTITY_CONSUMED_POWER] = _state(ENTITY_CONSUMED_POWER, "1", stale)
    elif case == "missing_load":
        del plant.states[ENTITY_CONSUMED_POWER]
    elif case == "missing_pv":
        del plant.states[ENTITY_PV_POWER]
    elif case == "pv_first_stale_zero":
        with service.store.session() as session:
            session.get(BatteryActionRow, action_id).intent_json = (
                '{"charge_mode": "Command Charging (PV First)"}'
            )
        plant.states[s.battery_control_mode_select_entity] = _state(
            s.battery_control_mode_select_entity, "Command Charging (PV First)", now
        )
    elif case in {"fresh_reported_load", "fresh_reported_pv"}:
        entity = ENTITY_CONSUMED_POWER if case == "fresh_reported_load" else ENTITY_PV_POWER
        plant.states[entity] = replace(
            _state(entity, "1" if entity == ENTITY_CONSUMED_POWER else "0.001", stale),
            last_reported=now,
        )
    result = await service.control_battery(now)
    if case.startswith("fresh_reported"):
        assert result["result"] == "active"
        assert plant.calls == []
    else:
        assert result["result"] == ("cancelled" if case == "daylight_zero" else "failed")
        assert result["reason"] == (
            "solar_possible_legacy_blocked" if case == "daylight_zero"
            else "charge_sources_stale_or_missing"
        )
        assert plant.calls == _restore_calls(s)
