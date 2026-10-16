"""Only executable EV demand may influence the battery plan."""
import datetime as dt
import json

import pytest
from sqlalchemy import select

from energy_optimizer.service import Service
from energy_optimizer.store import EvTelemetry, Forecast, PlanStep, Price, Run, Store, Telemetry


async def planned_service(
    settings, store, monkeypatch, now, *, control_enabled=True, force_charge=False, **ev_fields,
):
    settings.ev_control_enabled = control_enabled
    service = Service(settings, store)
    service.ev_charge_to_100_active = force_charge
    with store.session() as session:
        session.add(Telemetry(ts=now, soc_pct=15, stale=False))
        session.add(EvTelemetry(
            **{"ts": now, "soc_pct": 20, "charging_status": "3", "switch_on": False,
               "stale": False, "fault": False, **ev_fields},
        ))
        for i in range(30):
            session.merge(Price(interval_start=now.replace(minute=0, second=0, microsecond=0)
                               + dt.timedelta(hours=i),
                                buy_gross=0.2,
                              sell_gross=0, source="api"))

    async def forecast(at, prices):
        grid = service._interval_grid(prices, at)
        return ({t: 0 for t, _ in grid}, {t: h for t, h in grid}, "ok", "ok", 1, {}, {})

    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    run_id = await service.run_optimise()
    with store.session() as session:
        run = session.get(Run, run_id)
        assert run.status == "ok", run.safety
        commitment = json.loads(run.safety)["ev_commitment"]
        steps = session.scalars(select(PlanStep).where(PlanStep.run_id == run_id)).all()
        session.expunge_all()
    return commitment, steps


async def test_expected_short_trip_return_is_informational_not_battery_demand(
    settings, store, monkeypatch,
):
    settings.ev_control_enabled = True
    settings.battery_control_grid_charge_enabled = False
    now = dt.datetime(2026, 9, 28, 14, tzinfo=dt.UTC)  # 16:00 Warsaw
    commitment, steps = await planned_service(settings, store, monkeypatch, now)
    energy = sum(step.ev_charge_kwh for step in steps)
    assert energy == 0
    arrival = now + dt.timedelta(minutes=30)
    assert commitment["available"] is False
    assert commitment["expected_connection_at"] == arrival.isoformat()
    assert commitment["availability_assumption"].startswith("expected return")
    assert commitment["ready_now"] is False
    assert commitment["ready_at"] is None
    assert commitment["current_deficit_stored_kwh"] == pytest.approx(3.27)
    assert commitment["planned_ac_kwh"] == 0
    # No solar or usable home battery: only the real household demand is imported.
    assert sum(step.grid_import_kwh for step in steps) == pytest.approx(30)


async def test_return_anchor_expires_without_sliding_after_replan_or_restart(
    settings, tmp_path, monkeypatch,
):
    db = str(tmp_path / "ev-return.sqlite")
    store = Store(db)
    store.create_all()
    departure = dt.datetime(2026, 9, 28, 10, tzinfo=dt.UTC)
    with store.session() as session:
        session.add(EvTelemetry(ts=departure - dt.timedelta(minutes=5), charging_status="2"))
        session.add(EvTelemetry(ts=departure, charging_status="3"))
    for elapsed in (15, 30, 60):
        now = departure + dt.timedelta(minutes=elapsed)
        # Reopen the on-disk database as a fresh process would; no in-memory episode state.
        store.engine.dispose()
        store = Store(db)
        commitment, steps = await planned_service(
            settings, store, monkeypatch, now, switch_changed=now,
        )
        assert commitment["expected_connection_at"] == (
            (departure + dt.timedelta(minutes=30)).isoformat() if elapsed < 30 else None
        )
        assert commitment["expected_return_expired"] is (elapsed >= 30)
        assert commitment["available"] is False
        assert commitment["ready_now"] is False
        assert commitment["current_deficit_stored_kwh"] == pytest.approx(3.27)
        assert all(step.ev_charge_kwh == 0 for step in steps)


@pytest.mark.parametrize("departure", [
    dt.datetime(2026, 3, 29, 0, 45, tzinfo=dt.UTC),  # spring clock jump
    dt.datetime(2026, 10, 25, 0, 45, tzinfo=dt.UTC),  # repeated autumn hour
])
async def test_missing_connection_history_and_dst_use_elapsed_time(
    settings, store, monkeypatch, departure,
):
    settings.ev_expected_absence_minutes = 45
    with store.session() as session:
        session.add(EvTelemetry(ts=departure, charging_status="3"))
        session.add(EvTelemetry(ts=departure + dt.timedelta(minutes=5), charging_status=None))
    now = departure + dt.timedelta(minutes=15)
    commitment, steps = await planned_service(settings, store, monkeypatch, now)
    arrival = departure + dt.timedelta(minutes=45)
    assert commitment["expected_connection_at"] == arrival.isoformat()
    assert all(s.ev_charge_kwh == 0 for s in steps
               if s.interval_start.replace(tzinfo=dt.UTC) < arrival)
    assert sum(s.ev_charge_kwh for s in steps) == 0


async def test_reconnection_ends_episode_and_next_unplug_starts_new_clock(
    settings, store, monkeypatch,
):
    now = dt.datetime(2026, 9, 28, 10, tzinfo=dt.UTC)
    with store.session() as session:
        session.add(EvTelemetry(ts=now - dt.timedelta(hours=2), charging_status="3"))
    connected, steps = await planned_service(
        settings, store, monkeypatch, now, charging_status="2",
    )
    assert connected["available"] is True
    assert connected["expected_connection_at"] is None
    assert connected["availability_assumption"].startswith("continued connection")
    assert steps[0].ev_charge_kwh > 0
    unplugged, steps = await planned_service(
        settings, store, monkeypatch, now + dt.timedelta(minutes=15),
    )
    assert unplugged["expected_connection_at"] == (now + dt.timedelta(minutes=45)).isoformat()
    assert steps[0].ev_charge_kwh == 0


async def test_expected_return_inside_partial_slot_does_not_admit_future_demand(
    settings, store, monkeypatch,
):
    departure = dt.datetime(2026, 10, 2, 7, 58, tzinfo=dt.UTC)
    with store.session() as session:
        session.add(EvTelemetry(ts=departure, charging_status="3"))
    now = dt.datetime(2026, 10, 2, 8, 22, 56, tzinfo=dt.UTC)
    commitment, steps = await planned_service(settings, store, monkeypatch, now)
    assert commitment["expected_connection_at"] == (
        departure + dt.timedelta(minutes=30)
    ).isoformat()
    assert steps[0].interval_start.replace(tzinfo=dt.UTC) == now
    assert steps[0].dt_hours == pytest.approx(424 / 3600)
    assert steps[0].ev_charge_kwh == 0
    assert steps[1].interval_start.replace(tzinfo=dt.UTC) == now.replace(minute=30, second=0)
    assert all(step.ev_charge_kwh == 0 for step in steps)


@pytest.mark.parametrize("connected", [False, True])
async def test_disabled_control_and_full_charge_override_never_schedule_ev(
    settings, store, monkeypatch, connected,
):
    now = dt.datetime(2026, 10, 16, 8, tzinfo=dt.UTC)
    commitment, steps = await planned_service(
        settings, store, monkeypatch, now, control_enabled=False, force_charge=True,
        charging_status="2" if connected else "3", power_kw=0,
    )
    assert commitment["control_enabled"] is False
    assert commitment["available"] is False
    assert commitment["ready_at"] is None
    assert commitment["planned_ac_kwh"] == 0
    assert commitment["current_deficit_stored_kwh"] == pytest.approx(3.27)
    assert all(step.ev_charge_kwh == 0 and not step.ev_planned_on for step in steps)
    assert sum(step.grid_import_kwh for step in steps) == pytest.approx(30)


@pytest.mark.parametrize("soc,power,expected", [(20, 1.8, 0.24), (99, 1.8, 10.9*.01/.9)])
async def test_manual_charging_is_fixed_current_slot_load_not_a_flexible_schedule(
    settings, store, monkeypatch, soc, power, expected,
):
    now = dt.datetime(2026, 10, 16, 8, 7, tzinfo=dt.UTC)
    commitment, steps = await planned_service(
        settings, store, monkeypatch, now, control_enabled=False,
        soc_pct=soc, charging_status="2", charging_active=True, switch_on=True,
        switch_changed=now, power_kw=power,
    )
    steps.sort(key=lambda step: step.interval_start)
    assert steps[0].dt_hours == pytest.approx(8/60)
    assert steps[0].grid_import_kwh == pytest.approx(8/60+expected, abs=1e-6)
    assert all(step.ev_charge_kwh == 0 and not step.ev_planned_on for step in steps)
    assert all(step.grid_import_kwh == pytest.approx(step.dt_hours, abs=1e-6)
               for step in steps[1:])
    assert commitment["observed_current_slot_ac_kwh"] == pytest.approx(expected)
    assert commitment["planned_ac_kwh"] == 0
    with store.session() as session:
        forecast = session.scalar(select(Forecast).where(
            Forecast.run_id == steps[0].run_id, Forecast.kind == "load",
            Forecast.interval_start == now.replace(minute=0),
        ))
        # The persisted total forecast includes manual energy once, matching the solver.
        assert forecast.value == pytest.approx(1 + expected/(53/60))


async def test_enabled_connected_override_keeps_readiness_and_minimum_off_time(
    settings, store, monkeypatch,
):
    now = dt.datetime(2026, 10, 16, 8, tzinfo=dt.UTC)
    commitment, steps = await planned_service(
        settings, store, monkeypatch, now, force_charge=True, charging_status="2",
        switch_on=False, switch_changed=now,
    )
    steps.sort(key=lambda step: step.interval_start)
    assert commitment["available"] is True
    assert commitment["ready_at"] is not None
    assert commitment["shortfall_ac_kwh"] == 0
    assert sum(step.ev_charge_kwh for step in steps) == pytest.approx(10.9*.8/.9, abs=1e-5)
    assert steps[0].ev_charge_kwh == 0  # Minimum OFF dwell still applies to the override.
    assert steps[1].ev_charge_kwh > 0


@pytest.mark.parametrize("fields", [
    {"stale": True}, {"power_kw": None}, {"power_kw": float("nan")},
    {"power_kw": -1}, {"power_kw": float("inf")},
    {"ts": dt.datetime(2026, 10, 16, 7, tzinfo=dt.UTC)},
])
async def test_invalid_manual_power_does_not_invent_charging_demand(
    settings, store, monkeypatch, fields,
):
    now = dt.datetime(2026, 10, 16, 8, tzinfo=dt.UTC)
    commitment, steps = await planned_service(
        settings, store, monkeypatch, now, control_enabled=False,
        **{"power_kw": 1.8, "switch_on": True, "charging_status": "2", **fields},
    )
    assert commitment["observed_current_slot_ac_kwh"] == 0
    assert all(step.ev_charge_kwh == 0 for step in steps)
    assert sum(step.grid_import_kwh for step in steps) == pytest.approx(30)


@pytest.mark.parametrize("fields", [
    {"soc_pct": None}, {"stale": True}, {"fault": True},
    {"charging_status": "unknown"}, {"soc_pct": 100},
    {"ts": dt.datetime(2026, 9, 28, 9, tzinfo=dt.UTC)},
])
async def test_ineligible_telemetry_does_not_invent_return(settings, store, monkeypatch, fields):
    now = dt.datetime(2026, 9, 28, 10, tzinfo=dt.UTC)
    commitment, steps = await planned_service(settings, store, monkeypatch, now, **fields)
    assert commitment["expected_connection_at"] is None
    assert commitment["available"] is False
    assert sum(s.ev_charge_kwh for s in steps) == 0
    if fields.get("soc_pct", 20) is None or fields.get("stale") or "ts" in fields:
        assert commitment["status"] == "unknown"
        assert commitment["soc_trajectory"] == []


def test_expected_absence_config_default_override_and_validation(monkeypatch):
    from pydantic import ValidationError

    from energy_optimizer.config import Settings

    assert Settings(_env_file=None).ev_expected_absence_minutes == 30
    monkeypatch.setenv("EO_EV_EXPECTED_ABSENCE_MINUTES", "12.5")
    assert Settings(_env_file=None).ev_expected_absence_minutes == 12.5
    for invalid in (-1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ev_expected_absence_minutes=invalid)
