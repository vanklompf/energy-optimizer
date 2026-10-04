"""Non-actuating regressions for replacement-plan coverage and energy accounting."""
import asyncio
import datetime as dt
import json

import pytest
from sqlalchemy import select

from energy_optimizer.mode_optimiser import Mode, ModeOptimiseResult, ModeStepResult, optimise_modes
from energy_optimizer.service import Service
from energy_optimizer.store import EvControlStatus, EvTelemetry, PlanStep, Price, Run, Telemetry


@pytest.mark.parametrize("seconds", [0, 60, 60.001, 476])
def test_grid_keeps_only_remaining_duration(settings, store, seconds):
    service = Service(settings, store)
    floor = dt.datetime(2026, 10, 2, 7, 15, tzinfo=dt.UTC)
    now = floor + dt.timedelta(seconds=seconds)
    prices = [Price(interval_start=floor.replace(minute=0), buy_gross=1, sell_gross=0)]
    steps = service._build_intervals(prices, {floor: 0.5}, {floor: 0.25}, now=now)
    remaining = (900 - seconds) / 3600
    assert steps[0].interval_start == now.isoformat()
    assert steps[0].dt_hours == pytest.approx(remaining)
    assert steps[0].load_energy_kwh == pytest.approx(remaining)
    assert steps[0].pv_energy_kwh == pytest.approx(2 * remaining)
    assert steps[1].interval_start == (floor + dt.timedelta(minutes=15)).isoformat()


@pytest.mark.parametrize("stop", [False, True])
async def test_successful_off_boundary_replan_preserves_charge_or_applies_explicit_stop(
    settings, store, monkeypatch, stop,
):
    settings.ev_control_enabled = True
    if stop:
        settings.ev_minimum_target_soc_pct = 20
        settings.ev_optional_value_pln_kwh = 0
        settings.ev_full_value_pln_kwh = 0
    now = dt.datetime(2026, 10, 2, 7, 22, 56, tzinfo=dt.UTC)
    service = Service(settings, store)
    service.ev_grid_connection_status = "On Grid"
    service.ev_grid_connection_sampled_at = now
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    with store.session() as session:
        session.add(Telemetry(ts=now, soc_pct=settings.battery_soc_min_pct, stale=False))
        session.add(EvTelemetry(
            ts=now, soc_pct=20, charging_status="0", switch_on=True,
            switch_changed=now - dt.timedelta(minutes=10), power_kw=settings.ev_charge_power_kw,
            fault=False, stale=False,
        ))
        session.add(Run(run_id="previous", ts=now - dt.timedelta(minutes=1), status="ok",
                        mode="dry_run", horizon_hours=1, known_price_hours=1))
        session.add(PlanStep(run_id="previous", interval_start=now.replace(minute=15, second=0),
                             dt_hours=0.25, ev_planned_on=True))
        for i in range(3):
            session.add(Price(interval_start=now.replace(minute=0, second=0)
                              + dt.timedelta(hours=i), buy_gross=0.1, sell_gross=0, source="api"))

    async def forecast(at, prices):
        grid = service._interval_grid(prices, at)
        return ({t: 0 for t, _ in grid}, {t: h for t, h in grid}, "ok", "ok", 1,
                {t: "ok" for t, _ in grid}, {})

    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    run_id = await service.run_optimise()
    await service.control_ev_charging(now)
    with store.session() as session:
        steps = list(session.scalars(select(PlanStep).where(PlanStep.run_id == run_id)
                                    .order_by(PlanStep.interval_start)))
        control = session.get(EvControlStatus, "current")
        assert control.planned_on is (not stop)
        assert control.desired_on is (not stop)
        assert control.action == ("turn_off" if stop else "none")
        assert steps[0].dt_hours == pytest.approx(424 / 3600)
        assert steps[0].ev_charge_kwh == pytest.approx(
            0 if stop else settings.ev_charge_power_kw * 424 / 3600
        )
        assert steps[0].grid_import_kwh == pytest.approx(
            steps[0].dt_hours + steps[0].ev_charge_kwh, abs=1e-5,
        )
        assert json.loads(session.get(Run, run_id).safety)["plan_timing"]["model_start_at"] == (
            now.isoformat()
        )
    _, _, identity, _ = service.build_battery_control_intent(now)
    assert identity == now.replace(minute=15, second=0)
    with pytest.raises(ValueError, match="no current plan interval"):
        service.build_battery_control_intent(now + dt.timedelta(hours=4))


@pytest.mark.parametrize("first_available", [False, True])
def test_short_first_slot_and_final_remainder_reach_full_target(settings, store, first_available):
    from dataclasses import replace

    service = Service(settings, store)
    start = dt.datetime(2026, 10, 2, 7, 22, 56, tzinfo=dt.UTC)
    price = Price(interval_start=start.replace(minute=0, second=0), buy_gross=0.1, sell_gross=0)
    intervals = service._build_intervals([price], {}, {}, now=start, ev_available=True)
    intervals[0] = replace(intervals[0], ev_available=first_available,
                           ev_must_charge=first_available)
    target = settings.ev_charge_power_kw * 0.4
    params = replace(service.optimiser_params(), ev_joint=True, ev_target_ac_kwh=target,
                     ev_minimum_ac_kwh=target, ev_force_charge=True,
                     ev_charge_power_kw=settings.ev_charge_power_kw)
    result = optimise_modes(intervals, 0, params)
    assert result.status == "optimal"
    assert sum(s.ev_charge_kwh for s in result.steps) == pytest.approx(target, abs=1e-5)
    for interval, step in zip(intervals, result.steps, strict=True):
        assert step.ev_charge_kwh <= settings.ev_charge_power_kw * interval.dt_hours + 1e-6
    assert bool(result.steps[0].ev_charge_kwh > 0) is first_available


@pytest.mark.parametrize("delay,expected", [(0, "ok"), (480, "ok"), (7200, "blocked")])
async def test_publication_checks_actual_coverage(settings, store, monkeypatch, delay, expected):
    service = Service(settings, store)
    settings.battery_control_max_telemetry_age_seconds = 10000
    settings.battery_control_max_plan_age_seconds = 10000
    settings.optimise_min_price_hours = 1
    started = dt.datetime(2026, 10, 2, 7, 22, 56, tzinfo=dt.UTC)
    clock = [started]
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: clock[0])
    with store.session() as session:
        session.add(Telemetry(ts=started, soc_pct=50, stale=False))
        session.add(Price(interval_start=started.replace(minute=0, second=0),
                          buy_gross=0.1, sell_gross=0, source="api"))

    async def forecast(at, prices):
        grid = service._interval_grid(prices, at)
        return ({t: 0 for t, _ in grid}, {t: h for t, h in grid}, "ok", "ok", 1, {}, {})

    async def solve(intervals, *args):
        clock[0] += dt.timedelta(seconds=delay)
        return ModeOptimiseResult(status="optimal", objective_pln=0, steps=[
            ModeStepResult(interval_start=i.interval_start, dt_hours=i.dt_hours,
                           mode=Mode.LOCAL_MSC,
                           commanded_battery_kwh=0, battery_charge_kwh=0, battery_discharge_kwh=0,
                           grid_import_kwh=i.load_energy_kwh, grid_export_kwh=0, soc_kwh_end=5,
                           soc_pct_end=50, expected_cost_pln=0) for i in intervals
        ])

    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    monkeypatch.setattr("energy_optimizer.service.optimise_modes_bounded", solve)
    run_id = await service.run_optimise()
    with store.session() as session:
        run = session.get(Run, run_id)
        assert run.status == expected
        assert run.ts.replace(tzinfo=dt.UTC) == started
        if expected == "blocked":
            assert "publication-time coverage" in run.safety


async def test_partial_replans_cannot_restart_terminal_aligned_battery_action(settings, store):
    from energy_optimizer.action_domain import ActionKind, ActionSpec
    from energy_optimizer.action_store import create_for_interval
    from energy_optimizer.store import BatteryActionRow

    settings.mode = "control"
    settings.battery_control_enabled = True
    settings.battery_export_enabled = True
    service = Service(settings, store)
    aligned = dt.datetime(2026, 10, 2, 7, 15, tzinfo=dt.UTC)
    end = aligned + dt.timedelta(minutes=15)
    with store.session() as session:
        action, _ = create_for_interval(session, ActionSpec(
            interval_start=aligned, interval_end=end, source_run_id="original",
            kind=ActionKind.EXPORT, requested_power_kw=2, target_energy_kwh=0.5, cutoff_soc_pct=15,
        ))
        action.status = "COMPLETED"
        action_id = action.action_id
    for index, seconds in enumerate((476, 500)):
        now = aligned + dt.timedelta(seconds=seconds)
        duration = (end - now).total_seconds() / 3600
        with store.session() as session:
            session.add(Run(run_id=str(index), ts=now, mode="control", status="ok",
                            horizon_hours=duration, known_price_hours=1))
            session.add(PlanStep(run_id=str(index), interval_start=now, dt_hours=duration,
                                 planner_mode="EXPORT", commanded_battery_kwh=2 * duration,
                                 grid_export_kwh=2 * duration))
        intent, _, identity, _ = service.build_battery_control_intent(now)
        assert identity == aligned == intent.interval_start
        assert intent.requested_power_kw == pytest.approx(2)
        result = await service._drive_battery_action(now, asyncio.Event())
        assert result == {"result": "interval_already_handled", "action_id": action_id}
    with store.session() as session:
        assert len(list(session.scalars(select(BatteryActionRow)))) == 1
