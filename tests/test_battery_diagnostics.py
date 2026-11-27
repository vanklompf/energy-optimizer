import asyncio
import datetime as dt
import json
from contextlib import contextmanager

import pytest
from sqlalchemy import delete, select

from energy_optimizer.action_domain import ActionKind
from energy_optimizer.action_store import record_outcome
from energy_optimizer.battery_diagnostics import (
    power_snapshot,
    pv_first_charge_observation,
    record_pv_first_charge_context,
    record_response_incident,
    record_response_readmission,
)
from energy_optimizer.ha_client import ENTITY_BATTERY_POWER, ENTITY_EMS_MODE
from energy_optimizer.pv_export import CeilingSettling, observe
from energy_optimizer.store import BatteryActionRow, BatteryCommandEvent, Forecast, Store, Telemetry
from test_battery_control_loop import _seed_active_action, _service, _state
from test_pv_export import states


def test_ceiling_diagnostics_warn_without_rejecting_displayed_equality():
    service = _service()
    now = dt.datetime.now(dt.UTC)
    readings = states(service.settings, now, soc=10.5, ceiling=10.5, battery=0.245)
    reason, evidence = observe(
        readings, settings=service.settings, capabilities=service.effective_capabilities,
        cutoff=10.5, now=now, requested_at=now-dt.timedelta(seconds=25),
    )
    assert reason is None
    assert "pv_export_charging_at_ceiling" in evidence["warnings"]
    assert evidence["ceiling_diagnostics"]["soc_minus_cutoff_pct"] == 0
    assert evidence["verification_elapsed_seconds"] == 25
    assert evidence["snapshot"]["charge_limit_kw"] == 8.8
    assert "raw_power_balance_residual_kw" in evidence["snapshot"]


def test_settling_energy_counts_distinct_post_write_reports_and_skips_gaps():
    service = _service()
    s = service.settings
    start = dt.datetime.now(dt.UTC)
    tracker = CeilingSettling(start, 10.5)

    def sample(seconds, power=0.24):
        now = start + dt.timedelta(seconds=seconds)
        return tracker.observe({ENTITY_BATTERY_POWER: _state(
            ENTITY_BATTERY_POWER, str(power), now,
        )}, s, now)

    sample(-5)
    sample(0)
    sample(5)
    sample(5)
    result = sample(35)
    assert result["distinct_battery_reports"] == 2
    assert result["sampled_charge_kwh"] == pytest.approx(0.002)
    assert result["covered_seconds"] == 30
    assert result["configured_soc_step_energy_kwh"] == pytest.approx(0.01808)
    result = sample(35 + s.battery_control_max_telemetry_age_seconds + 1)
    assert result["skipped_gaps"] == 1
    assert result["sampled_charge_kwh"] == pytest.approx(0.002)


def test_snapshot_missing_and_nonfinite_values_remain_unknown():
    service = _service()
    now = dt.datetime.now(dt.UTC)
    snapshot = power_snapshot({ENTITY_BATTERY_POWER: _state(
        ENTITY_BATTERY_POWER, "nan", now,
    )}, service.settings, now)
    assert snapshot["battery_power_kw"] is None
    assert snapshot["charge_limit_kw"] is None
    assert snapshot["raw_power_balance_residual_kw"] is None


def test_pv_first_diagnostics_distinguish_grid_replacement_from_charge_taper():
    s = _service().settings

    def sample(pv, battery=6):
        snapshot = {"pv_power_kw": pv, "load_kw": 1, "battery_power_kw": battery,
                    "grid_import_kw": 1 + battery / s.eta_charge - pv, "grid_export_kw": 0}
        return pv_first_charge_observation(snapshot, s, 6)

    dark, solar, taper = sample(0), sample(2), sample(2, 4)
    assert dark["measured_net_grid_kw"] - solar["measured_net_grid_kw"] == pytest.approx(2)
    assert solar["battery_tracking_error_kw"] == 0
    assert solar["modeled_balance_residual_kw"] == pytest.approx(0)
    assert taper["battery_tracking_error_kw"] == -2
    assert solar["eta_charge_assumption"] == s.eta_charge
    assert "curtailed_pv_kw" not in solar


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), "unavailable"])
def test_pv_first_diagnostics_do_not_fill_missing_source_values(value):
    result = pv_first_charge_observation(
        {"pv_power_kw": value, "grid_import_kw": 2, "grid_export_kw": 0,
         "battery_power_kw": value, "load_kw": 1}, _service().settings, 6,
    )
    assert result["modeled_net_grid_kw"] is None
    assert result["modeled_balance_residual_kw"] is None
    assert result["battery_tracking_error_kw"] is None
    assert result["pv_exceeds_requested_charge_input"] is None


def test_pv_first_context_survives_forecast_expiry_and_store_reopen(tmp_path):
    service = _service()
    path = str(tmp_path / "charge-audit.sqlite")
    service.store = Store(path)
    service.store.create_all()
    now = dt.datetime(2026, 11, 26, 12, 5, tzinfo=dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE)
    with service.store.session() as session:
        for index in range(-1, 8):
            session.add(Telemetry(
                ts=now-dt.timedelta(minutes=index), pv_kw=index, load_kw=0.3,
                batt_charge_kw=0.1, batt_discharge_kw=0, grid_import_kw=0,
                grid_export_kw=0, soc_pct=40, ems_mode="Maximum Self Consumption",
                stale=index == 0,
            ))
        for kind in ["pv", "pv_raw", "load"]:
            session.add(Forecast(run_id="run-1", interval_start=now.replace(minute=0),
                                 kind=kind, value=2, confidence="ok"))
    with service.store.diagnostic_session() as session:
        record_pv_first_charge_context(
            session, action_id, service.settings, service.effective_capabilities, now,
        )
    with service.store.session() as session:
        session.execute(delete(Forecast))
        session.execute(delete(Telemetry))
    service.store.engine.dispose()
    reopened = Store(path)
    with reopened.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "DIAGNOSTIC",
        ))
        context = json.loads(event.physical_json)
        assert context["phase"] == "pv_first_charge_context"
        assert context["limits"]["battery_max_charge_kw"] == 8.8
        assert len(context["hourly_forecasts"]) == 3
        assert len(context["preceding_telemetry"]) == 5
        assert [row["pv_kw"] for row in context["preceding_telemetry"]] == [4, 3, 2, 1, 0]
        assert context["preceding_telemetry"][-1]["stale"] is True


@pytest.mark.parametrize("offset,power", [(-1, "0.2"), (1, "nan"), (1000, "0.2")])
def test_settling_does_not_integrate_future_invalid_or_stale_reports(offset, power):
    service = _service()
    start = dt.datetime.now(dt.UTC)
    tracker = CeilingSettling(start, 10.5)
    source = start + dt.timedelta(seconds=1)
    snapshot = tracker.observe({ENTITY_BATTERY_POWER: _state(
        ENTITY_BATTERY_POWER, power, source,
    )}, service.settings, source+dt.timedelta(seconds=offset))
    assert snapshot["distinct_battery_reports"] == 0
    assert snapshot["sampled_charge_kwh"] == 0


def test_incident_history_is_bounded_and_survives_reopening_store(tmp_path):
    service = _service()
    path = str(tmp_path / "audit.sqlite")
    service.store = Store(path)
    service.store.create_all()
    now = dt.datetime.now(dt.UTC)
    action_id = _seed_active_action(service, now, kind=ActionKind.EXPORT)
    with service.store.session() as session:
        for index in range(8):
            session.add(BatteryCommandEvent(
                event_id=str(index), action_id=action_id, phase="MONITOR",
                created_at=now+dt.timedelta(seconds=index),
                physical_json=json.dumps({"snapshot": {"index": index}}),
            ))
    with service.store.diagnostic_session() as session:
        record_response_incident(session, action_id, "export_command_response_lost", {"power": 0})
    service.store.engine.dispose()
    reopened = Store(path)
    with reopened.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "DIAGNOSTIC",
        ))
        bundle = json.loads(event.physical_json)
        assert [item["snapshot"]["index"] for item in bundle["preceding_monitors"]] == [4, 5, 6, 7]
        assert bundle["recovery_action_id"] == action_id


def test_readmission_ignores_no_write_cancellations_and_stops_after_success():
    service = _service()
    now = dt.datetime.now(dt.UTC)
    failed = _seed_active_action(service, now-dt.timedelta(hours=1), kind=ActionKind.EXPORT)
    blocked = _seed_active_action(service, now-dt.timedelta(minutes=30), kind=ActionKind.EXPORT)
    current = _seed_active_action(service, now, kind=ActionKind.EXPORT)
    with service.store.session() as session:
        session.get(BatteryActionRow, failed).status = "FAILED"
        session.get(BatteryActionRow, failed).failure_reason = "export_command_response_lost"
        session.get(BatteryActionRow, blocked).status = "CANCELLED"
        session.get(BatteryActionRow, blocked).active_at = None
        record_response_readmission(session, current)
    later = _seed_active_action(service, now+dt.timedelta(minutes=15), kind=ActionKind.EXPORT)
    with service.store.session() as session:
        record_response_readmission(session, later)
        events = list(session.scalars(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "DIAGNOSTIC",
        )))
        assert len(events) == 1
        assert json.loads(events[0].physical_json)["failed_action_id"] == failed


@pytest.mark.parametrize("kind", [ActionKind.EXPORT, ActionKind.GRID_CHARGE])
async def test_monitor_failure_captures_limits_history_and_cleanup_is_not_blocked(
    monkeypatch, kind,
):
    service = _service()
    s = service.settings
    # Noon UTC is night at the synthetic site's longitude, regardless of test time.
    now = dt.datetime(2026, 11, 13, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.battery_loop.utcnow", lambda: now)
    action_id = _seed_active_action(service, now, kind=kind)
    charging = kind is ActionKind.GRID_CHARGE
    readings = states(s, now, battery=0.056 if charging else -0.064,
                      soc=94.9 if charging else 77.7, pv=0, load=0.155, export=0)
    readings[s.battery_control_remote_ems_switch_entity].state = "on"
    readings[s.battery_control_mode_select_entity].state = (
        "Command Charging (Grid First)" if charging else s.battery_control_export_command_mode
    )
    readings[ENTITY_EMS_MODE].state = "Remote EMS"

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_states(self, entities):
            return {entity: readings.get(entity) for entity in entities}

    restored = []

    async def restore(*args):
        restored.append(args)
        return {"result": "failed"}

    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", Ha)
    monkeypatch.setattr(service, "_restore_action", restore)
    with service.store.session() as session:
        record_outcome(session, action_id, phase="MONITOR", observed_state="REMOTE_EXPORT",
                       physical={"snapshot": {"before": True}})
    await service._monitor_action(action_id, now, asyncio.Event())
    assert restored[-1][2] == ("monitor_grid_flow_invalid" if charging
                               else "export_command_response_lost")
    with service.store.session() as session:
        event = session.scalar(select(BatteryCommandEvent).where(
            BatteryCommandEvent.phase == "DIAGNOSTIC",
        ))
        bundle = json.loads(event.physical_json)
        assert bundle["snapshot"]["discharge_limit_kw"] == 9.6
        assert bundle["preceding_monitors"][0]["snapshot"] == {"before": True}

    @contextmanager
    def broken_diagnostics():
        raise RuntimeError("diagnostic store unavailable")
        yield

    monkeypatch.setattr(service.store, "diagnostic_session", broken_diagnostics)
    await service._monitor_action(action_id, now, asyncio.Event())
    assert len(restored) == 2
