"""Same-mode slot continuation through the real lifecycle/controller and fake HA."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind
from energy_optimizer.action_store import get_in_flight
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
)
from energy_optimizer.sigenergy_control import SigenergyController
from energy_optimizer.store import (
    BatteryActionRow,
    BatteryCommandEvent,
    ControllerStateRow,
    PlanStep,
    Price,
    Run,
    Telemetry,
)
from test_battery_control_loop import _seed_active_action, _seed_plan, _service, _settings
from test_sigenergy_control import FakeHa, _state


@pytest.fixture
def continuation_site(monkeypatch):
    boundary = dt.datetime(2026, 10, 14, 12, 15, tzinfo=dt.UTC)
    clock = [boundary + dt.timedelta(seconds=4)]

    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    for module in ("battery_loop", "service"):
        monkeypatch.setattr(f"energy_optimizer.{module}.utcnow", lambda: clock[0])
    monkeypatch.setattr("energy_optimizer.sigenergy_control.dt", SimpleNamespace(
        datetime=FixedDateTime, UTC=dt.UTC, timedelta=dt.timedelta,
    ))

    def make(kind):
        settings = _settings(mode="control", battery_control_enabled=True, ha_token="dummy",
                             ntfy_topic="")
        service = _service(settings)
        _seed_plan(service, clock[0], **(
            {"grid_to_battery": 0.625} if kind is ActionKind.GRID_CHARGE
            else {"battery_to_grid": 0.625}
        ))
        old_id = _seed_active_action(
            service, boundary - dt.timedelta(seconds=30), kind=kind,
        )
        mode = ("Command Charging (Grid First)" if kind is ActionKind.GRID_CHARGE
                else "Command Discharging (ESS First)")
        with service.store.session() as session:
            old = session.get(BatteryActionRow, old_id)
            old.created_at = boundary - dt.timedelta(minutes=15)
            old.active_at = old.created_at
            old.last_sample_at = boundary - dt.timedelta(seconds=30)
            old.last_power_kw = 2
            old.last_soc_pct = 50
            old.delivered_energy_kwh = 2 * 870 / 3600
            old.physical_json = json.dumps({"snapshot": {"command_mode": mode}})
            session.add(Telemetry(ts=clock[0], soc_pct=50, load_kw=0.1, pv_kw=0, stale=False))
            session.add(Price(interval_start=boundary.replace(minute=0), buy_gross=0.2,
                              sell_gross=0.5, source="api"))

        class PlantHa(FakeHa):
            broken_response = False

            async def get_states(self, entity_ids):
                # Each emulated plant report has its own source timestamp.
                clock[0] += dt.timedelta(milliseconds=1)
                remote = self.states[settings.battery_control_remote_ems_switch_entity].state
                selected = self.states[settings.battery_control_mode_select_entity].state
                power = 0.0
                if remote == "on" and selected.startswith("Command Charging"):
                    power = float(self.states[settings.battery_control_charge_limit_entity].state)
                elif remote == "on" and selected.startswith("Command Discharging"):
                    power = -float(
                        self.states[settings.battery_control_discharge_limit_entity].state,
                    )
                if self.broken_response and selected != "Standby":
                    power = 0.0
                exchange = (0.1 + max(power, 0) / settings.eta_charge
                            + min(power, 0) * settings.eta_discharge)
                values = {
                    ENTITY_BATTERY_POWER: str(power), ENTITY_CONSUMED_POWER: "0.1",
                    ENTITY_GRID_IMPORT_POWER: str(max(0, exchange)) if power else "0",
                    ENTITY_GRID_EXPORT_POWER: str(max(0, -exchange)) if power else "0",
                    ENTITY_SOC: "50", ENTITY_PV_POWER: "0",
                    ENTITY_EMS_MODE: "Remote EMS" if remote == "on" else "Maximum Self Consumption",
                }
                for entity, value in values.items():
                    self.states[entity] = replace(_state(entity, value), last_updated=clock[0],
                                                  last_reported=clock[0])
                return await super().get_states(entity_ids)

        ha = PlantHa(number_register_ack_reliable=True)
        ha.states = {
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "on"),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, mode),
            settings.battery_control_charge_limit_entity: _state(
                settings.battery_control_charge_limit_entity, "2"),
            settings.battery_control_discharge_limit_entity: _state(
                settings.battery_control_discharge_limit_entity, "2"),
        }

        @asynccontextmanager
        async def client(*args, **kwargs):
            yield ha

        async def watchdog(now):
            return True, "ok"

        async def yield_poll(seconds):
            await asyncio.sleep(0)

        monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", client)
        monkeypatch.setattr(service, "_watchdog_health", watchdog)
        monkeypatch.setattr("energy_optimizer.sigenergy_control.SigenergyController",
                            lambda *args, **kwargs: SigenergyController(
                                *args, **kwargs, sleep=yield_poll,
                            ))
        return service, ha, old_id, boundary, clock

    return make


@pytest.mark.parametrize("kind", [ActionKind.EXPORT, ActionKind.GRID_CHARGE])
async def test_adjacent_same_mode_continues_without_reset_and_splits_accounting(
    continuation_site, kind,
):
    service, ha, old_id, boundary, clock = continuation_site(kind)
    result = await service.control_battery(clock[0])
    with service.store.session() as session:
        outcomes = [(r.status, r.reason, r.blockers_json)
                    for r in session.scalars(select(BatteryActionRow))]
    assert result["result"] == "active", outcomes
    new_id = result["action_id"]
    assert new_id != old_id
    assert not any(domain == "switch" for domain, _, _ in ha.calls)
    assert not any(data.get("option") == "Standby" for _, _, data in ha.calls)
    with service.store.session() as session:
        old = session.get(BatteryActionRow, old_id)
        new = session.get(BatteryActionRow, new_id)
        assert old.status == "COMPLETED"
        assert new.status == "ACTIVE"
        assert get_in_flight(session).action_id == new_id
        assert old.delivered_energy_kwh == pytest.approx(0.5)
        assert old.last_sample_at.replace(tzinfo=dt.UTC) == boundary
        anchor = new.last_sample_at.replace(tzinfo=dt.UTC)
        carried = 2 * (anchor - boundary).total_seconds() / 3600
        assert new.delivered_energy_kwh == pytest.approx(carried)
        assert new.target_energy_kwh == pytest.approx(carried + 2.5 * (
            new.interval_end.replace(tzinfo=dt.UTC) - anchor).total_seconds() / 3600)
        evidence = json.loads(old.physical_json)
        assert evidence["continued_remote"] is True
        assert evidence["local_restored"] is False
        assert evidence["successor_action_id"] == new_id
        assert json.loads(new.intent_json)["continued_from_action_id"] == old_id
        assert session.get(ControllerStateRow, "current").last_fallback_at is None
    writes = len(ha.calls)
    clock[0] = boundary + dt.timedelta(seconds=34)
    assert (await service.control_battery(clock[0]))["action_id"] == new_id
    assert len(ha.calls) == writes
    with service.store.session() as session:
        assert len(list(session.scalars(select(BatteryActionRow)))) == 2
    clock[0] = boundary + dt.timedelta(minutes=15, seconds=4)
    stopped = await service.control_battery(clock[0])
    assert stopped["verified_local"] is True
    with service.store.session() as session:
        assert session.get(BatteryActionRow, new_id).observed_state == "LOCAL_MSC"
        assert session.get(ControllerStateRow, "current").last_fallback_at is not None


@pytest.mark.parametrize("stop", [
    "local", "failed_plan", "planning", "direction", "mode", "cutoff", "blocked",
])
async def test_unsuitable_successor_restores_local(continuation_site, stop):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.EXPORT)
    with service.store.session() as session:
        if stop == "failed_plan":
            session.get(Run, "run-1").status = "blocked"
        if stop in {"local", "direction"}:
            step = session.scalar(select(PlanStep))
            step.planner_mode = "LOCAL_MSC" if stop == "local" else "GRID_CHARGE"
            step.grid_export_kwh = 0
            step.grid_import_kwh = 0 if stop == "local" else 0.625
        if stop == "mode":
            session.scalar(select(Telemetry)).pv_kw = 1
        if stop == "blocked":
            session.scalar(select(Telemetry)).stale = True
    if stop == "cutoff":
        service.settings.battery_soc_min_pct = 20
    service._planning_in_progress = stop == "planning"
    if stop == "planning":
        clock[0] = boundary + dt.timedelta(seconds=11)
    result = await service.control_battery(clock[0])
    assert result["result"] == "completed"
    assert result["verified_local"] is True
    assert sum(call[:2] == ("switch", "turn_off") for call in ha.calls) == 1
    assert any(domain == "switch" and call == "turn_off" for domain, call, _ in ha.calls)
    with service.store.session() as session:
        assert get_in_flight(session) is None
        assert session.get(BatteryActionRow, old_id).observed_state == "LOCAL_MSC"


async def test_failed_continuation_recovers_successor_locally(continuation_site):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.EXPORT)
    service.settings = service.settings.model_copy(update={
        "battery_control_physical_verify_timeout_seconds": 0.02,
    })
    ha.broken_response = True
    result = await service.control_battery(clock[0])
    assert result["result"] == "failed"
    assert result["verified_local"] is True
    assert sum(call[:2] == ("switch", "turn_off") for call in ha.calls) == 1
    with service.store.session() as session:
        entry = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "ENTRY",
        ))
        evidence = json.loads(entry.physical_json)
        assert evidence["verified"] is False
        assert evidence["command_verified"] is False
        assert evidence["recovery_verified"] is True
        old = session.get(BatteryActionRow, old_id)
        assert json.loads(old.physical_json)["continued_remote"] is False
        assert get_in_flight(session) is None
        assert session.get(ControllerStateRow, "current").state == "LOCAL_MSC"
        assert list(session.scalars(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "RESTORE",
        )))


@pytest.mark.parametrize("change", ["remote_off", "mode", "hard_export_limit"])
async def test_continuation_rechecks_live_state_before_command(
    continuation_site, monkeypatch, change,
):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.EXPORT)
    if change == "remote_off":
        ha.states[service.settings.battery_control_remote_ems_switch_entity] = _state(
            service.settings.battery_control_remote_ems_switch_entity, "off",
        )
    else:
        original = ha.get_states

        async def changed(entity_ids):
            states = await original(entity_ids)
            if ha.states[service.settings.battery_control_remote_ems_switch_entity].state == "on":
                if change == "mode" and ENTITY_PV_POWER in states:
                    states[ENTITY_PV_POWER] = replace(states[ENTITY_PV_POWER], state="1")
                if change == "hard_export_limit" and ENTITY_GRID_EXPORT_POWER in states:
                    states[ENTITY_GRID_EXPORT_POWER] = replace(
                        states[ENTITY_GRID_EXPORT_POWER],
                        state=str(service.effective_capabilities.grid_export_limit_kw + 0.01),
                    )
            return states

        monkeypatch.setattr(ha, "get_states", changed)
    result = await service.control_battery(clock[0])
    assert result["result"] == ("cancelled" if change == "mode" else "failed")
    assert result["verified_local"] is True
    assert not any(domain == "switch" and call == "turn_on" for domain, call, _ in ha.calls)
    assert not any(data.get("entity_id") == service.settings.battery_control_discharge_limit_entity
                   and data.get("value") == 2.5 for _, _, data in ha.calls)


async def test_simultaneous_boundary_ticks_admit_one_successor(continuation_site):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.EXPORT)
    now = clock[0]
    first, second = await asyncio.gather(service.control_battery(now), service.control_battery(now))
    assert first["action_id"] == second["action_id"]
    with service.store.session() as session:
        assert len(list(session.scalars(select(BatteryActionRow)))) == 2
        assert len(list(session.scalars(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "ENTRY",
        )))) == 1


async def test_interrupted_successor_uses_existing_startup_restore(continuation_site, monkeypatch):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.EXPORT)
    entered = asyncio.Event()

    async def interrupted(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(SigenergyController, "apply_intent", interrupted)
    task = asyncio.create_task(service.control_battery(clock[0]))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with service.store.session() as session:
        assert session.get(BatteryActionRow, old_id).status == "COMPLETED"
        assert get_in_flight(session).status == "STARTING"
    result = await service.reconcile_battery_on_startup()
    assert result["verified_local"] is True
    with service.store.session() as session:
        assert get_in_flight(session) is None


@pytest.mark.parametrize("kind", [ActionKind.EXPORT, ActionKind.GRID_CHARGE])
@pytest.mark.parametrize("replacement", ["compatible", "failed", "local"])
async def test_boundary_waits_for_replacement_then_reauthorizes(
    continuation_site, monkeypatch, kind, replacement,
):
    service, ha, old_id, boundary, clock = continuation_site(kind)
    service._planning_in_progress = True
    with service.store.session() as session:
        session.get(Run, "run-1").status = "blocked"
    waiting = asyncio.Event()
    original = service._continuation_diagnostic

    def diagnostic(*args):
        original(*args)
        waiting.set()

    monkeypatch.setattr(service, "_continuation_diagnostic", diagnostic)

    async def publish():
        await waiting.wait()
        with service.store.session() as session:
            run = session.get(Run, "run-1")
            run.status = "blocked" if replacement == "failed" else "ok"
            run.safety = json.dumps({"plan_timing": {"published_at": clock[0].isoformat()}})
            if replacement == "local":
                session.scalar(select(PlanStep)).planner_mode = "LOCAL_MSC"
        service._planning_in_progress = False

    task = asyncio.create_task(publish())
    result = await asyncio.wait_for(service.control_battery(clock[0]), 2)
    await task
    if replacement == "compatible":
        assert result["result"] == "active"
        assert not any(call[0] == "switch" for call in ha.calls)
        with service.store.session() as session:
            old = session.get(BatteryActionRow, old_id)
            new = session.get(BatteryActionRow, result["action_id"])
            assert old.status == "COMPLETED"
            assert old.last_sample_at.replace(tzinfo=dt.UTC) == boundary
            assert old.delivered_energy_kwh == pytest.approx(0.5)
            assert new.delivered_energy_kwh > 0
    else:
        assert result["verified_local"] is True
        assert ha.calls[0][:2] == ("switch", "turn_off")
        with service.store.session() as session:
            events = [json.loads(e.physical_json) for e in session.scalars(
                select(BatteryCommandEvent).where(BatteryCommandEvent.phase == "DIAGNOSTIC"),
            )]
        rejected = next(e for e in events if e["phase"] == "continuation_rejected")
        assert rejected["latest_run_status"] == ("blocked" if replacement == "failed" else "ok")
        assert rejected["published_at"] is not None


@pytest.mark.parametrize("failure", ["deadline", "blocked_read", "watchdog", "hard_limit"])
async def test_boundary_grace_is_bounded_and_keeps_monitoring(
    continuation_site, monkeypatch, failure,
):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.EXPORT)
    # The fixture starts four seconds after the boundary: only 0.1 s remain.
    monkeypatch.setattr("energy_optimizer.battery_loop.BOUNDARY_PLAN_GRACE_SECONDS", 4.1)
    service._planning_in_progress = True
    if failure == "watchdog":
        async def unhealthy(now):
            return False, "heartbeat_expired"
        monkeypatch.setattr(service, "_watchdog_health", unhealthy)
    original = ha.get_states

    async def failed_read(entity_ids):
        if (ha.states[service.settings.battery_control_remote_ems_switch_entity].state == "on"
                and ENTITY_BATTERY_POWER in entity_ids):
            if failure == "blocked_read":
                await asyncio.Event().wait()
            if failure == "hard_limit":
                states = await original(entity_ids)
                states[ENTITY_GRID_EXPORT_POWER] = replace(
                    states[ENTITY_GRID_EXPORT_POWER], state="7.0",
                )
                return states
        return await original(entity_ids)

    monkeypatch.setattr(ha, "get_states", failed_read)
    result = await asyncio.wait_for(service.control_battery(clock[0]), 2)
    assert result["verified_local"] is True
    assert ha.calls[0][:2] == ("switch", "turn_off")
    with service.store.session() as session:
        assert get_in_flight(session) is None
        assert len(list(session.scalars(select(BatteryActionRow)))) == 1


async def test_charge_guard_retains_offending_power_and_source_report(continuation_site):
    service, ha, old_id, boundary, clock = continuation_site(ActionKind.GRID_CHARGE)
    # Monitor the old higher power against the new 0.474 kW action limit.
    with service.store.session() as session:
        action = session.get(BatteryActionRow, old_id)
        action.requested_power_kw = 0.47434
        action.interval_end = boundary + dt.timedelta(minutes=15)
        action.target_energy_kwh = 10
    result = await service.control_battery(clock[0])
    assert result["reason"] == "charge_power_outside_bound"
    assert result["verified_local"] is True
    with service.store.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "MONITOR",
        ))
    snapshot = json.loads(event.physical_json)["snapshot"]
    assert snapshot["battery_power_kw"] == 2
    assert snapshot["requested_power_kw"] == 0.47434
    assert snapshot["entities"][ENTITY_BATTERY_POWER]["last_reported"] is not None
