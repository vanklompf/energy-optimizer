"""Native PV selling warns on ineffective flow without stopping healthy control."""
import asyncio
import datetime as dt
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind, ActionStatus
from energy_optimizer.battery_control import (
    ControlDirection,
    PlanModeSnapshot,
    intent_from_plan_mode,
)
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    AckStatus,
    HaState,
)
from energy_optimizer.mode_optimiser import Mode, optimise_modes, predict_transition
from energy_optimizer.pv_export import charge_ceiling_pct, observe
from energy_optimizer.replay import ReplayInterval, evaluate_replay
from energy_optimizer.safety import SafetyReport, Status
from energy_optimizer.sigenergy_control import SigenergyController
from energy_optimizer.store import (
    BatteryActionRow,
    BatteryCommandEvent,
    ControllerStateRow,
    PlanStep,
)
from test_battery_control_loop import _seed_active_action, _seed_plan, _service, _settings
from test_mode_optimiser import interval, params
from test_sigenergy_control import FakeHa


def test_pv_surplus_can_be_sold_without_artificial_battery_discharge():
    p = params(minimum_export_spread_pln_kwh=2, fixed_activation_cost_pln=0.1,
               terminal_soc_salvage_pln_kwh=0.5)
    inputs = [interval(12, pv_energy_kwh=1, load_energy_kwh=0.6, sell_price=1.5)]
    result = optimise_modes(inputs, 5, p)
    step = result.steps[0]
    assert result.status == "optimal"
    assert step.mode is Mode.PV_EXPORT
    assert step.commanded_battery_kwh == step.battery_discharge_kwh == step.battery_charge_kwh == 0
    assert step.grid_export_kwh == pytest.approx(0.4)  # Below the remote-export 0.5-kW floor.
    assert step.soc_kwh_end == pytest.approx(5)
    replay = evaluate_replay([ReplayInterval(1, 1, 0.6, 1, 1.5)], result.steps,
                              soc_start_kwh=5, params=p)
    assert replay.ending_soc_kwh == 5
    assert replay.battery_throughput_kwh == 0
    assert optimise_modes(inputs, 5,
                          replace(p, export_enabled=False)).steps[0].mode is Mode.LOCAL_MSC


def test_native_pv_export_clips_at_meter_limit_and_does_not_charge_excess():
    p = params(site_export_limit_kw=1, minimum_export_spread_pln_kwh=2)
    step = optimise_modes([interval(12, pv_energy_kwh=5, load_energy_kwh=1)], 5, p).steps[0]
    assert step.mode is Mode.PV_EXPORT
    assert step.grid_export_kwh == pytest.approx(1)
    actual = predict_transition(soc_start_kwh=5, net_demand_kwh=-4, pv_energy_kwh=5,
                                dt_hours=1, mode=step.mode, commanded_battery_kwh=0, params=p)
    assert actual.pv_clipped_kwh == pytest.approx(3)
    assert actual.battery_charge_kwh == actual.battery_discharge_kwh == 0
    # Clouds do not force a grid-export setpoint; native MSC supplies the house.
    cloudy = predict_transition(soc_start_kwh=5, net_demand_kwh=1, pv_energy_kwh=0,
                                 dt_hours=1, mode=step.mode, commanded_battery_kwh=0, params=p)
    assert cloudy.grid_export_kwh == cloudy.grid_import_kwh == 0
    assert cloudy.battery_discharge_kwh == pytest.approx(1 / p.eta_discharge)


@pytest.mark.parametrize("sell,buy_later", [(-0.1, 1), (0.2, 10)])
def test_store_instead_when_pv_sale_is_unattractive(sell, buy_later):
    result = optimise_modes([
        interval(12, pv_energy_kwh=2, sell_price=sell),
        interval(13, load_energy_kwh=2, buy_price=buy_later, sell_price=0),
    ], 2, params(minimum_export_spread_pln_kwh=2))
    assert result.steps[0].mode is Mode.LOCAL_MSC
    assert result.steps[0].battery_charge_kwh > 0


def states(s, now, *, battery=0, pv=0.3, load=0.1, export=0.2, soc=50, ceiling=50):
    values = {
        ENTITY_BATTERY_POWER: battery, ENTITY_CONSUMED_POWER: load,
        ENTITY_GRID_IMPORT_POWER: 0, ENTITY_GRID_EXPORT_POWER: export,
        ENTITY_PV_POWER: pv, ENTITY_SOC: soc, ENTITY_EMS_MODE: "Maximum Self Consumption",
        s.battery_control_remote_ems_switch_entity: "off",
        s.battery_control_mode_select_entity: "Standby",
        s.battery_control_charge_cutoff_entity: ceiling,
        s.battery_control_discharge_cutoff_entity: 0,
        s.battery_control_charge_limit_entity: 8.8,
        s.battery_control_discharge_limit_entity: 9.6,
    }
    return {key: HaState(key, str(value), now, {}, last_reported=now)
            for key, value in values.items()}


@pytest.mark.parametrize("overrides,reason", [
    ({}, None),  # 200 W export is perfectly valid.
    ({"pv": 0, "load": 0.5, "battery": -0.55, "export": 0}, None),
    ({"soc": 49, "battery": 0.2, "export": 0}, None),  # Recharge to frozen ceiling.
    ({"soc": 50, "battery": 0.5, "export": 0}, None),
    ({"soc": 50.2, "battery": 0.5, "export": 0}, None),
    ({"soc": 50.200001, "battery": 0.5, "export": 0},
     "pv_export_charge_ceiling_not_enforced"),
    ({"soc": 50.3, "battery": 0, "export": 0}, None),
    ({"battery": -2, "export": 2}, None),
    ({"ceiling": 100}, "pv_export_charge_ceiling_changed"),
    ({"export": 7}, "pv_export_site_limit_exceeded"),
])
def test_native_policy_observations(overrides, reason):
    service = _service()
    now = dt.datetime.now(dt.UTC)
    observed, _ = observe(states(service.settings, now, **overrides), settings=service.settings,
                          capabilities=service.effective_capabilities, cutoff=50, now=now)
    assert observed == reason
    assert charge_ceiling_pct(50.19, service.settings) == 50.1


@pytest.mark.parametrize("overrides,warning", [
    ({"battery": -0.477, "load": 0.094, "pv": 0, "export": 0.145},
     "pv_export_unexpected_battery_export"),
    ({"battery": 0.245, "export": 0}, "pv_export_charging_at_ceiling"),
    ({"pv": 0, "export": 0}, "pv_export_no_surplus"),
])
async def test_ineffective_selling_warns_and_keeps_monitoring(
    monkeypatch, caplog, overrides, warning,
):
    service = _service(_settings(mode="control", battery_control_enabled=True))
    now = dt.datetime.now(dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.PV_EXPORT)
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        action.cutoff_soc_pct = 50
    restore = AsyncMock()
    monkeypatch.setattr(service, "_restore_action", restore)
    for offset in (0, 30):
        checked = now + dt.timedelta(seconds=offset)
        result = await service._monitor_pv_export(
            action, states(service.settings, checked, **overrides), checked, asyncio.Event(),
        )
        assert result["result"] == "active"
    restore.assert_not_awaited()
    assert warning in caplog.text
    with service.store.session() as session:
        assert session.get(BatteryActionRow, action_id).status == "ACTIVE"
        assert session.get(ControllerStateRow, "current") is None
        events = list(session.scalars(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id,
            BatteryCommandEvent.phase == "MONITOR",
        )))
        assert len(events) == 2
        assert all(event.error_code is None for event in events)
        assert all(warning in json.loads(event.physical_json)["snapshot"]["warnings"]
                   for event in events)


@pytest.mark.parametrize("overrides,reason", [
    ({"battery": 0.5, "soc": 50.3}, "pv_export_charge_ceiling_not_enforced"),
    ({"battery": -2, "export": 7}, "pv_export_site_limit_exceeded"),
    ({"battery": -2, "ceiling": 100}, "pv_export_charge_ceiling_changed"),
])
async def test_native_monitor_still_restores_on_safety_or_charge_ceiling_failure(
    monkeypatch, overrides, reason,
):
    service = _service(_settings(mode="control", battery_control_enabled=True))
    now = dt.datetime.now(dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.PV_EXPORT)
    with service.store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        action.cutoff_soc_pct = 50
    restore = AsyncMock(return_value={"result": "restored"})
    monkeypatch.setattr(service, "_restore_action", restore)
    result = await service._monitor_pv_export(
        action, states(service.settings, now, **overrides), now, asyncio.Event(),
    )
    assert result["result"] == "restored"
    assert restore.await_args.args[:3] == (action_id, ActionStatus.FAILED, reason)


@pytest.mark.parametrize("feed,reason", [
    ("live", None),
    ("dead", "pv_export_telemetry_stale"),
    ("nonzero_stale", "pv_export_telemetry_stale"),
    ("future", "pv_export_telemetry_stale"),
])
def test_unchanged_settings_soc_and_zero_power_use_live_plant_evidence(feed, reason):
    service = _service()
    now = dt.datetime.now(dt.UTC)
    readings = states(service.settings, now)
    for entity in (ENTITY_SOC, ENTITY_BATTERY_POWER, ENTITY_GRID_IMPORT_POWER,
                   service.settings.battery_control_charge_cutoff_entity):
        readings[entity] = replace(readings[entity], last_updated=now - dt.timedelta(days=2),
                                   last_reported=now - dt.timedelta(days=2))
    if feed == "dead":
        readings = {key: replace(value, last_updated=now - dt.timedelta(days=2),
                                  last_reported=now - dt.timedelta(days=2))
                    for key, value in readings.items()}
    if feed == "nonzero_stale":
        readings[ENTITY_BATTERY_POWER] = replace(readings[ENTITY_BATTERY_POWER], state="0.1")
    if feed == "future":
        readings[ENTITY_SOC] = replace(readings[ENTITY_SOC],
                                       last_reported=now + dt.timedelta(seconds=1))
    result, _ = observe(readings, settings=service.settings,
                        capabilities=service.effective_capabilities, cutoff=50, now=now)
    assert result == reason


class NativeHa(FakeHa):
    """Native physics only; the remote-enable switch must never be needed."""
    def __init__(self, settings, *, honors_ceiling=True, static_reports=False):
        super().__init__(states=states(settings, dt.datetime.now(dt.UTC), ceiling=100),
                         number_register_ack_reliable=True, number_ack=AckStatus.ACKNOWLEDGED)
        self.settings = settings
        self.honors_ceiling = honors_ceiling
        self.static_reports = static_reports
        self.soc = 50.0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get_states(self, entity_ids):
        s = self.settings
        if not self.honors_ceiling:
            self.soc = min(50.9, self.soc + 0.1)
        ceiling = self.states[s.battery_control_charge_cutoff_entity].as_float()
        charging = not self.honors_ceiling or ceiling > self.soc
        self.states.update(states(s, dt.datetime.now(dt.UTC), battery=2.7 if charging else 0,
                                  pv=3, load=0.3, export=0 if charging else 2.7,
                                  soc=self.soc, ceiling=ceiling))
        if self.static_reports:
            old = dt.datetime.now(dt.UTC) - dt.timedelta(days=2)
            for entity, state in self.states.items():
                if (entity == ENTITY_SOC or entity.startswith("number.")
                        or entity == ENTITY_BATTERY_POWER and state.as_float() == 0):
                    self.states[entity] = replace(state, last_updated=old, last_reported=old)
        return await super().get_states(entity_ids)


def intent(service, now):
    return intent_from_plan_mode(
        PlanModeSnapshot(now, 0.25, Mode.PV_EXPORT, 0, 0, 0.05),
        settings=service.settings, capabilities=service.effective_capabilities,
        source_run_id="run-1", now=now, expiry=now + dt.timedelta(minutes=15),
    )


@pytest.mark.parametrize("honors", [True, False])
@pytest.mark.parametrize("static_reports", [True, False])
async def test_ceiling_entry_and_restoration_without_remote_on(honors, static_reports):
    service = _service(_settings(mode="control", battery_control_enabled=True,
                                 battery_control_command_poll_seconds=0.001))
    service.settings.battery_control_physical_verify_timeout_seconds = 0.05
    ha = NativeHa(service.settings, honors_ceiling=honors, static_reports=static_reports)
    async def fast_sleep(_):
        await asyncio.sleep(0)
    controller = SigenergyController(ha, service.settings, sleep=fast_sleep)
    result = await controller.apply_intent(intent(service, dt.datetime.now(dt.UTC)))
    if honors:
        assert result.trigger_failure_reason is None
        assert result.control.physical_verified
        assert result.verification["charge_ceiling_pct"] == 50
        restored = await controller.fallback("interval_expired", verify_charge_ceiling=True)
        assert restored.control.physical_verified
    else:
        assert result.trigger_failure_reason == "pv_export_charge_ceiling_not_enforced"
        assert result.verification["recovery_verified"]
        command = result.verification["command"]
        assert command["ceiling_diagnostics"]["charging_at_displayed_ceiling"] is True
        assert command["settling"]["distinct_battery_reports"] > 0
        assert command["snapshot"]["charge_limit_kw"] == 8.8
        assert command["verification_elapsed_seconds"] >= 0
    assert ha.states[service.settings.battery_control_charge_cutoff_entity].as_float() == 100
    assert not any(domain == "switch" and method == "turn_on" for domain, method, _ in ha.calls)
    assert ha.states[service.settings.battery_control_discharge_cutoff_entity].as_float() == 0
    assert not any(
        domain == "number" and data["value"] == 0
        and data["entity_id"] != service.settings.battery_control_discharge_cutoff_entity
        for domain, _, data in ha.calls
    )


@pytest.mark.parametrize("blocked", ["dry_run", "battery_disabled", "export_disabled"])
async def test_native_policy_disabled_gates_send_no_commands(blocked):
    service = _service(_settings(mode="control", battery_control_enabled=True))
    requested = intent(service, dt.datetime.now(dt.UTC))
    if blocked == "dry_run":
        service.settings.mode = "dry_run"
    elif blocked == "battery_disabled":
        service.settings.battery_control_enabled = False
    else:
        service.settings.battery_export_enabled = False
    ha = NativeHa(service.settings)
    result = await SigenergyController(ha, service.settings).apply_intent(requested)
    assert result.control.failure_reason == "export_not_enabled"
    assert ha.calls == []


async def test_idle_battery_cannot_falsely_verify_a_stuck_charge_ceiling():
    service = _service(_settings(mode="control", battery_control_enabled=True))

    class StuckCeilingHa(NativeHa):
        async def set_number(self, entity_id, value, **kwargs):
            if entity_id == self.settings.battery_control_charge_cutoff_entity:
                value = 50  # Simulate accepted service calls but an unchanged register.
            return await super().set_number(entity_id, value, **kwargs)

    ha = StuckCeilingHa(service.settings)
    ha.states.update(states(service.settings, dt.datetime.now(dt.UTC), ceiling=50))
    async def fast_sleep(_):
        await asyncio.sleep(0)
    result = await SigenergyController(ha, service.settings, sleep=fast_sleep).fallback(
        "shutdown", verify_charge_ceiling=True,
    )
    assert result.control.failure_reason == "fallback_charge_ceiling_unverified"
    assert not result.verification["recovery_verified"]
    assert result.lockout
    assert not any(method == "turn_on" for _, method, _ in ha.calls)


async def test_local_policy_survives_clouds_continues_and_restores_on_shutdown(monkeypatch):
    service = _service(_settings(mode="control", battery_control_enabled=True, ha_token="dummy",
                                 battery_control_command_poll_seconds=0.001))
    now = dt.datetime.now(dt.UTC)
    _seed_plan(service, now)
    with service.store.session() as session:
        session.scalar(select(PlanStep)).planner_mode = "PV_EXPORT"
    ha = NativeHa(service.settings)
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", lambda *a, **kw: ha)
    async def authorize(*args, **kwargs):
        return SafetyReport(status=Status.OK, control_authorized=True), {}
    monkeypatch.setattr(service, "_evaluate_battery_authorization", authorize)
    # Current wall clock must lie inside the action for the physical adapter.
    now = dt.datetime.now(dt.UTC)
    with service.store.session() as session:
        step = session.scalar(select(PlanStep))
        step.interval_start = now
    result = await service._drive_battery_action(now, asyncio.Event())
    assert result["result"] == "active"
    with service.store.session() as session:
        action = session.get(BatteryActionRow, result["action_id"])
        assert action.kind == ActionKind.PV_EXPORT
        assert action.cutoff_soc_pct == 50
        assert action.requested_power_kw == action.target_energy_kwh == 0
        assert service._intent_from_action(action).direction is ControlDirection.PV_EXPORT
        assert session.scalar(select(ControllerStateRow)).state == "LOCAL_PV_EXPORT"
    # This must not run the remote minimum-power, target-energy or discharge-floor checks.
    cloudy = states(service.settings, now, battery=-0.55, load=0.5, pv=0, export=0)
    monitored = await service._monitor_pv_export(action, cloudy, now, asyncio.Event())
    assert monitored["result"] == "active"
    current = dt.datetime.now(dt.UTC)
    boundary = current.replace(minute=current.minute // 15 * 15, second=0, microsecond=0)
    with service.store.session() as session:
        # Put the predecessor in the previous real quarter-hour. The lifecycle
        # deliberately rejects handoffs at arbitrary, unaligned timestamps.
        old = session.get(BatteryActionRow, action.action_id)
        old.interval_start = boundary - dt.timedelta(minutes=15)
        old.interval_end = boundary
        old.last_sample_at = boundary - dt.timedelta(seconds=1)
        session.scalar(select(PlanStep)).interval_start = boundary
    ha.soc = 49.19
    before = len(ha.calls)
    continued = await service._drive_battery_action(current, asyncio.Event())
    assert continued["result"] == "active"
    assert continued["action_id"] != action.action_id
    with service.store.session() as session:
        old = session.get(BatteryActionRow, action.action_id)
        new = session.get(BatteryActionRow, continued["action_id"])
        assert old.status == "COMPLETED"
        assert json.loads(old.physical_json)["continued_local_policy"] is True
        assert new.cutoff_soc_pct == 49.1
        assert new.target_energy_kwh == new.delivered_energy_kwh == 0
    assert not any(data.get("entity_id") == service.settings.battery_control_charge_cutoff_entity
                   and data.get("value") == 100 for _, _, data in ha.calls[before:])
    stopped = await service._restore_action(continued["action_id"], ActionStatus.ABORTED,
                                            "shutdown", asyncio.Event())
    assert stopped["result"] == "aborted"
    assert ha.states[service.settings.battery_control_charge_cutoff_entity].as_float() == 100
