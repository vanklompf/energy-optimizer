"""Expected connection is a planning assumption, never relay authorization."""
import datetime as dt
import json

import pytest
from sqlalchemy import select

from energy_optimizer.service import Service
from energy_optimizer.store import EvTelemetry, PlanStep, Price, Run, Store, Telemetry


async def planned_service(settings, store, monkeypatch, now, **ev_fields):
    service = Service(settings, store)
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


async def test_unplugged_known_soc_is_included_in_joint_short_trip_energy(
    settings, store, monkeypatch,
):
    settings.ev_control_enabled = True
    settings.battery_control_grid_charge_enabled = False
    now = dt.datetime(2026, 9, 28, 14, tzinfo=dt.UTC)  # 16:00 Warsaw
    commitment, steps = await planned_service(settings, store, monkeypatch, now)
    energy = sum(step.ev_charge_kwh for step in steps)
    assert energy > 0
    arrival = now + dt.timedelta(minutes=30)
    deadline = now + dt.timedelta(hours=2)
    assert commitment["available"] is False
    assert commitment["expected_connection_at"] == arrival.isoformat()
    assert commitment["availability_assumption"].startswith("expected return")
    assert commitment["ready_now"] is False
    assert sum(step.ev_charge_kwh for step in steps
               if arrival <= step.interval_start.replace(tzinfo=dt.UTC) < deadline) > 0
    assert all(step.ev_charge_kwh == 0 for step in steps
               if step.interval_start.replace(tzinfo=dt.UTC) < arrival)
    # No solar or initial usable home battery: EV must appear in the joint grid balance.
    assert sum(step.grid_import_kwh for step in steps) >= 30 + energy - 1e-5


async def test_return_anchor_survives_replanning_and_service_restart(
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
            departure + dt.timedelta(minutes=30)
        ).isoformat()
        assert commitment["available"] is False
        assert commitment["ready_now"] is False
        assert commitment["current_deficit_stored_kwh"] == pytest.approx(3.27)
        if elapsed >= 30:
            assert steps[0].ev_charge_kwh > 0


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
    assert sum(s.ev_charge_kwh for s in steps) > 0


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


async def test_expected_return_inside_partial_slot_waits_for_next_boundary(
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
    assert steps[1].ev_charge_kwh > 0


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
