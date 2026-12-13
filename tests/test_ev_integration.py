"""Policy, physical dispatch and whole-horizon regressions for joint EV planning."""
import datetime as dt
import json
from contextlib import nullcontext
from dataclasses import replace
from zoneinfo import ZoneInfo

import pulp
import pytest

from energy_optimizer.config import Settings
from energy_optimizer.ev import apply_ev_shortfall_warning, build_ev_requirements, ev_commitment
from energy_optimizer.mode_optimiser import Mode, optimise_modes, predict_transition
from energy_optimizer.safety import SafetyReport, Status
from test_mode_optimiser import interval, params


def joint(**overrides):
    return params(ev_joint=True, ev_charge_power_kw=1.8, ev_target_ac_kwh=3.0,
                  **overrides)


def test_cheap_grid_reaches_full_with_a_final_partial_slot():
    slots = [interval(i, ev_available=True, buy_price=0.2) for i in range(4)]
    p = joint(grid_charge_enabled=False, export_enabled=False)
    result = optimise_modes(slots, 2, p)
    assert result.status == "optimal"
    energy = [s.ev_charge_kwh for s in result.steps if s.ev_charge_kwh > 1e-6]
    assert energy == pytest.approx([1.8, 1.2])
    assert sum(s.grid_import_kwh for s in result.steps) == pytest.approx(3)


def test_expensive_optional_grid_is_deferred():
    result = optimise_modes(
        [interval(i, ev_available=True, buy_price=2.0) for i in range(4)], 2, joint()
    )
    assert result.status == "optimal"
    assert sum(s.ev_charge_kwh for s in result.steps) == pytest.approx(0)


def test_daytime_recovery_waits_for_price_cap():
    slots = [
        interval(i, ev_available=True, ev_readiness_active=True, buy_price=3 if i < 2 else 0.1)
        for i in range(4)
    ]
    result = optimise_modes(slots, 2, joint(ev_minimum_ac_kwh=2.0))
    assert result.status == "optimal"
    assert [step.ev_charge_kwh for step in result.steps] == pytest.approx([0, 0, 1.8, 1.2])


def test_reach_minimum_before_window_opens():
    slots = [
        interval(i, ev_available=True, ev_readiness_active=i >= 2, buy_price=0.8 if i < 2 else 0.1)
        for i in range(4)
    ]
    result = optimise_modes(slots, 2, joint(ev_minimum_ac_kwh=1.8))
    assert result.status == "optimal"
    assert sum(s.ev_charge_kwh for s in result.steps[:2]) >= 1.8 - 1e-6


def test_overnight_ev_uses_cheap_grid_despite_valuable_future_export():
    start = dt.datetime(2026, 11, 29, 20, tzinfo=dt.UTC)
    slots = [
        interval(i, ev_available=True, ev_required_soon=True, buy_price=buy, dt_hours=0.25,
                 interval_start=(start + dt.timedelta(minutes=15*i)).isoformat())
        for i, buy in enumerate([1.0, 1.81, 1.8, 1.0, 1.0])
    ]
    slots.append(interval(5, interval_start=(start + dt.timedelta(minutes=75)).isoformat(),
                          buy_price=4, sell_price=3, load_energy_kwh=1))
    p = replace(joint(ev_optional_value_pln_kwh=1.8),
                ev_minimum_ac_kwh=0.6, ev_target_ac_kwh=0.6)
    result = optimise_modes(slots, 6, p)
    assert result.status == "optimal"
    assert [s.ev_charge_kwh for s in result.steps] == pytest.approx([0, 0, 0, .45, .15, 0])
    assert any(s.mode is Mode.GRID_CHARGE and s.ev_charge_kwh > 0 for s in result.steps)


def test_overnight_excludes_over_cap_unpublished_unavailable_and_no_headroom():
    base = interval(0, ev_available=True, ev_required_soon=True, buy_price=1, dt_hours=0.25)
    slots = [
        replace(base, dt_hours=0.125),
        replace(base, buy_price=1.01), replace(base, price_is_real=False),
        replace(base, ev_available=False), replace(base, load_energy_kwh=0.35),
    ]
    slots.append(interval(5, ev_available=True, ev_readiness_active=True, buy_price=.1,
                          dt_hours=.25))
    result = optimise_modes(slots, 2, joint(ev_minimum_ac_kwh=1.8, site_import_limit_kw=3))
    assert result.status == "optimal"
    assert [s.ev_charge_kwh for s in result.steps] == pytest.approx([.225, 0, 0, 0, 0, .45])
    assert result.diagnostics["overnight_ev"]["excluded_slots"] == {
        "above tariff cap": 1, "unpublished tariff": 1, "unavailable": 1,
        "insufficient import headroom": 1,
    }


def test_overnight_finishing_slot_reserves_full_power_for_grid_charge():
    slots = [interval(0, ev_required_soon=True, ev_available=True, buy_price=.1,
                      load_energy_kwh=1),
             interval(1, sell_price=4, buy_price=4)]
    p = replace(joint(site_import_limit_kw=4),
                ev_minimum_ac_kwh=.2, ev_target_ac_kwh=.2)
    result = optimise_modes(slots, 2, p)
    first = result.steps[0]
    assert first.mode is Mode.GRID_CHARGE
    assert first.ev_charge_kwh == pytest.approx(.2)
    assert first.battery_charge_kwh / p.eta_charge == pytest.approx(4 - 1 - 1.8)
    assert first.grid_import_kwh == pytest.approx(1 + .2 + 1.2)


@pytest.mark.parametrize(("override", "expected"), [
    (False, [.45, 0, .45, 0]),
    (True, [.45, .45, .1, 0]),
])
def test_overnight_respects_current_dwell_and_full_charge_override(override, expected):
    slots = [interval(i, ev_required_soon=True, ev_available=True, ev_must_charge=i == 0,
                      dt_hours=.25, buy_price=price) for i, price in enumerate([1, .9, .4, .4])]
    p = replace(joint(ev_minimum_ac_kwh=.8, ev_force_charge=override), ev_target_ac_kwh=1)
    result = optimise_modes(slots, 2, p)
    assert [s.ev_charge_kwh for s in result.steps] == pytest.approx(expected)


@pytest.mark.parametrize("cheap_hours", [9, 2])
async def test_evening_plan_publishes_tariff_limited_morning_commitment(monkeypatch, cheap_hours):
    from energy_optimizer.store import EvTelemetry, Price, Run, Telemetry
    from test_battery_control_loop import _service, _settings

    service = _service(_settings(
        ev_control_enabled=True, ev_optional_value_pln_kwh=1.8,
        pv_lon=0, tz="Europe/Warsaw",
    ))
    now = dt.datetime(2026, 11, 29, 20, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    with service.store.session() as session:
        session.add(Telemetry(ts=now, soc_pct=76, stale=False))
        session.add(EvTelemetry(ts=now, soc_pct=14, switch_on=False, charging_status="2"))
        for hour in range(13):
            price = 1.05 if hour < cheap_hours else 2.5
            session.add(Price(interval_start=now + dt.timedelta(hours=hour),
                              buy_gross=price, sell_gross=price - .2, source="api"))

    async def forecast(at, prices):
        grid = service._interval_grid(prices, at)
        return ({t: 0 for t, _ in grid}, {t: .1 for t, _ in grid}, "ok", "ok", 1, {}, {})

    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    run_id = await service.run_optimise()
    with service.store.session() as session:
        run = session.get(Run, run_id)
        assert run.status == "ok", run.reason
        safety = json.loads(run.safety)
    commitment = safety["ev_commitment"]
    if cheap_hours == 9:
        assert commitment["status"] == "feasible"
        assert commitment["planned_ac_kwh"] == pytest.approx(10.9 * .86 / .9)
        assert not any("shortfall" in w for w in safety["warnings"])
    else:
        assert commitment["shortfall_ac_kwh"] == pytest.approx(10.9 * .86 / .9 - 2 * 1.8)
        assert any("40 above tariff cap" in w for w in safety["warnings"])


@pytest.mark.parametrize(("hour", "soc"), [(6, 60), (10, 60), (10, 20)])
def test_configured_morning_and_daytime_targets_drive_joint_planning(hour, soc):
    settings = Settings(tz="UTC", ev_capacity_kwh=3.6, ev_charge_efficiency=1)
    now = dt.datetime(2026, 9, 12, hour, tzinfo=dt.UTC)
    starts = [now + dt.timedelta(hours=i) for i in range(6)]
    req = build_ev_requirements(soc, now, starts, settings, interval_hours=[1] * 6)
    slots = [
        interval(i, interval_start=start.isoformat(), ev_available=True, buy_price=0.5,
                 ev_readiness_active=9 <= start.hour < 18,
                 ev_required_soon=start < req.departure_at)
        for i, start in enumerate(starts)
    ]
    p = replace(joint(), ev_minimum_ac_kwh=req.minimum_ac_kwh,
                ev_target_ac_kwh=req.target_ac_kwh)
    result = optimise_modes(slots, 2, p)
    assert result.status == "optimal"
    commitment = ev_commitment(req, result.steps, settings, now, available=True)
    assert commitment["shortfall_ac_kwh"] == pytest.approx(0, abs=1e-5)
    if hour < 9:
        assert sum(step.ev_charge_kwh for step in result.steps[:3]) == pytest.approx(
            req.target_ac_kwh,
        )
    elif soc < 50:
        assert result.steps[0].ev_charge_kwh > 0


def test_unattainable_readiness_leaves_feasible_house_plan():
    slots = [
        interval(i, ev_available=True, ev_readiness_active=True, load_energy_kwh=1, buy_price=2)
        for i in range(3)
    ]
    result = optimise_modes(
        slots, 2, joint(ev_minimum_ac_kwh=2, site_import_limit_kw=2, max_discharge_kw=0)
    )
    assert result.status == "optimal"
    assert all(s.ev_charge_kwh == 0 for s in result.steps)


@pytest.mark.parametrize("pv", [0, 1, 3, 10])
@pytest.mark.parametrize("soc", [2, 5, 9.8])
def test_joint_native_dispatch_matches_independent_transition(pv, soc):
    slots = [
        interval(i, ev_available=True, pv_energy_kwh=pv, load_energy_kwh=0.7, buy_price=0.2)
        for i in range(3)
    ]
    p = joint(
        grid_charge_enabled=False, export_enabled=False,
        inverter_limit_kw=4, site_export_limit_kw=3,
    )
    result = optimise_modes(slots, soc, p)
    assert result.status == "optimal"
    for slot, step in zip(slots, result.steps, strict=True):
        actual = predict_transition(
            soc_start_kwh=soc, net_demand_kwh=slot.load_energy_kwh + step.ev_charge_kwh - pv,
            pv_energy_kwh=pv, dt_hours=1, mode=Mode.LOCAL_MSC,
            commanded_battery_kwh=0, params=p,
        )
        assert step.soc_kwh_end == pytest.approx(actual.soc_kwh_end)
        assert step.grid_import_kwh == pytest.approx(actual.grid_import_kwh)
        assert step.grid_export_kwh == pytest.approx(actual.grid_export_kwh)
        soc = step.soc_kwh_end


@pytest.mark.parametrize("soc", [1.0, 2.0, 9.7])
@pytest.mark.parametrize("first_duration", [0.1, 0.25])
def test_joint_native_bounds_preserve_exhaustive_ev_optimum(soc, first_duration):
    """Check integer feasibility/economics against native replay, not the MILP bounds."""
    p = replace(
        joint(grid_charge_enabled=False, export_enabled=False, inverter_limit_kw=2,
              site_import_limit_kw=3, site_export_limit_kw=1, ev_optional_value_pln_kwh=2),
        ev_target_ac_kwh=0.8,
    )
    start = dt.datetime(2026, 10, 14, 10, tzinfo=dt.UTC)
    slots = [
        replace(interval(0), interval_start=(start + dt.timedelta(minutes=15*i)).isoformat(),
                dt_hours=first_duration if i == 0 else 0.25,
                ev_available=i != 2, pv_energy_kwh=pv, load_energy_kwh=0.2,
                buy_price=buy, sell_price=0.1)
        for i, (pv, buy) in enumerate([(0.05, 0.2), (0.4, -0.1), (1.8, 0.3), (0.1, 1.2)])
    ]

    def enumerate_cost(index, battery, delivered):
        if index == len(slots):
            return -delivered * p.ev_optional_value_pln_kwh
        slot = slots[index]
        capacity = p.ev_charge_power_kw * slot.dt_hours
        remaining = p.ev_target_ac_kwh - delivered
        choices = [0.0]
        if slot.ev_available and remaining > 1e-8:
            # Fixed-power slots or one final remainder that completes the target.
            choices.append(min(capacity, remaining))
        costs = []
        for energy in choices:
            try:
                native = predict_transition(
                    soc_start_kwh=battery,
                    net_demand_kwh=slot.load_energy_kwh + energy - slot.pv_energy_kwh,
                    pv_energy_kwh=slot.pv_energy_kwh, dt_hours=slot.dt_hours,
                    mode=Mode.LOCAL_MSC, commanded_battery_kwh=0, params=p,
                )
            except ValueError:  # Demand cannot be served within the physical import ceiling.
                continue
            cost = (native.grid_import_kwh * slot.buy_price
                    - native.grid_export_kwh * slot.sell_price
                    + (native.battery_charge_kwh + native.battery_discharge_kwh)
                    * p.degradation_cost_pln_per_kwh)
            costs.append(cost + enumerate_cost(index + 1, native.soc_kwh_end, delivered + energy))
        return min(costs, default=float("inf"))

    result = optimise_modes(slots, soc, p)
    assert result.status == "optimal"
    assert result.objective_pln == pytest.approx(enumerate_cost(0, soc, 0), abs=1e-6)


@pytest.mark.parametrize("hour,active,next_day", [
    (8, False, False), (9, True, False), (12, True, False),
    (17, True, False), (18, False, True), (23, False, True),
])
@pytest.mark.parametrize("date", [dt.date(2026, 3, 29), dt.date(2026, 10, 25)])
def test_local_readiness_window_and_dst(hour, active, next_day, date):
    now = dt.datetime.combine(date, dt.time(hour), ZoneInfo("Europe/Warsaw"))
    req = build_ev_requirements(20, now, [], Settings())
    assert req.readiness_active is active
    target = 50 if active else 100
    assert req.minimum_ac_kwh == pytest.approx(10.9 * (target - 20) / 100 / 0.9)
    local_deadline = req.departure_at.astimezone(ZoneInfo("Europe/Warsaw"))
    assert local_deadline.hour == 9
    assert local_deadline.date() == date + dt.timedelta(days=int(next_day))


def test_ev_only_shortfall_does_not_downgrade_core_plan():
    now = dt.datetime(2026, 9, 12, 14, tzinfo=dt.UTC)
    s = Settings()
    req = build_ev_requirements(1, now, [], s)
    report = SafetyReport(Status.OK)
    apply_ev_shortfall_warning(report, req, 15)
    assert report.status == Status.OK
    assert report.warnings
    assert ev_commitment(req, [], s, now, available=False)["status"] == "unavailable"


def test_optional_ev_does_not_disable_battery_grid_charge():
    slots = [
        interval(0, ev_available=True, buy_price=0.1),
        interval(1, load_energy_kwh=5, buy_price=3),
    ]
    result = optimise_modes(slots, 2, joint())
    assert result.status == "optimal"
    assert result.steps[0].ev_charge_kwh > 0
    assert result.steps[0].mode is Mode.GRID_CHARGE


def test_override_uses_earliest_slot_within_cap_even_after_taper():
    slots = [interval(i, ev_available=True, buy_price=3 if i == 0 else 0.1) for i in range(4)]
    slots[1] = replace(slots[1], buy_price=0.85, ev_top_up_progress=0.95)
    result = optimise_modes(slots, 2, joint(ev_force_charge=True))
    assert result.status == "optimal"
    assert [step.ev_charge_kwh for step in result.steps] == pytest.approx([0, 1.8, 1.2, 0])


def test_daytime_top_up_uses_falling_price_for_all_soc_above_minimum():
    slots = [
        interval(i, ev_available=True, ev_readiness_active=True, ev_top_up_progress=progress,
                 buy_price=buy)
        for i, (progress, buy) in enumerate([(0, 0.8), (0.75, 0.8), (0.9, 0.3)])
    ]
    result = optimise_modes(slots, 2, joint(ev_cheap_price_pln_kwh=0.6, max_discharge_kw=0))
    assert result.status == "optimal"
    assert [step.ev_charge_kwh for step in result.steps] == pytest.approx([1.8, 0, 1.2])


def test_taper_does_not_block_reaching_the_daytime_minimum():
    slots = [
        interval(i, ev_available=True, ev_readiness_active=True,
                 ev_top_up_progress=0.9, buy_price=0.85)
        for i in range(3)
    ]
    result = optimise_modes(slots, 2, joint(ev_minimum_ac_kwh=1.8, max_discharge_kw=0))
    assert result.status == "optimal"
    assert [step.ev_charge_kwh for step in result.steps] == pytest.approx([1.8, 0, 0])


@pytest.mark.parametrize(("sell", "energy"), [(0.2, 1.8), (1.2, 0)])
def test_solar_charging_respects_forgone_export_not_grid_tariff(sell, energy):
    result = optimise_modes(
        [interval(0, ev_available=True, buy_price=2, sell_price=sell, pv_energy_kwh=2)],
        9.8, replace(joint(), ev_target_ac_kwh=1.8),
    )
    assert result.status == "optimal"
    assert result.steps[0].ev_charge_kwh == pytest.approx(energy)
    assert result.steps[0].grid_import_kwh == pytest.approx(0)


@pytest.mark.parametrize(("next_buy", "energy"), [(0.3, 1.8), (1.5, 0)])
def test_house_battery_opportunity_cost_uses_next_household_deficit(next_buy, energy):
    result = optimise_modes(
        [interval(0, ev_available=True, buy_price=2),
         interval(1, buy_price=next_buy, load_energy_kwh=1)],
        6, replace(joint(ev_minimum_ac_kwh=1.8), ev_target_ac_kwh=1.8),
    )
    assert result.status == "optimal"
    assert result.steps[0].ev_charge_kwh == pytest.approx(energy)
    assert result.steps[0].grid_import_kwh == pytest.approx(0)


def test_configured_cheap_price_cannot_raise_cutoff(settings, store):
    from energy_optimizer.service import Service

    settings.ev_cheap_price_pln_kwh = 1.135874
    service = Service(settings, store)
    p = service.optimiser_params()
    assert p.ev_cheap_price_pln_kwh == settings.ev_cheap_price_pln_kwh
    slots = [
        interval(0, ev_available=True, ev_top_up_progress=0.95, buy_price=1.05),
        interval(1, ev_available=True, ev_top_up_progress=0.95, buy_price=0.90),
    ]
    result = optimise_modes(slots, p.soc_min_kwh, replace(
        p, ev_joint=True, ev_charge_power_kw=1.8, ev_target_ac_kwh=1.8,
    ))
    assert result.status == "optimal"
    assert [step.ev_charge_kwh for step in result.steps] == pytest.approx([0, 1.8])


@pytest.mark.parametrize("target,minimum", [(3.0, 1.8), (11.99, 5.94)])
def test_realistic_quarter_hour_horizon_finishes_with_optimal_plan(target, minimum):
    start = dt.datetime(2026, 9, 12, 18, tzinfo=dt.UTC)
    slots = [replace(interval(0), interval_start=(start + dt.timedelta(minutes=15*i)).isoformat(),
                     dt_hours=0.25, ev_available=True, ev_readiness_active=60 <= i < 96,
                     pv_energy_kwh=max(0, 1.3 - abs(i - 72) * 0.06),
                     load_energy_kwh=0.25, buy_price=0.3 if i < 32 else 1.1, sell_price=0.15)
             for i in range(108)]
    result = optimise_modes(
        slots, 4,
        replace(
            joint(ev_minimum_ac_kwh=minimum, fixed_activation_cost_pln=0.1,
                  minimum_export_spread_pln_kwh=0.1, grid_charge_margin_pln_kwh=0.1),
            ev_target_ac_kwh=target,
        ),
        solver=pulp.HiGHS(msg=False, timeLimit=50),
    )
    assert result.status == "optimal"
    assert result.solve_ms < 60_000


@pytest.mark.parametrize("export", [False, True])
async def test_unplugged_ev_shortfall_preserves_real_battery_authorization(monkeypatch, export):
    from energy_optimizer.ha_client import (
        ENTITY_CONSUMED_POWER,
        ENTITY_GRID_EXPORT_POWER,
        ENTITY_GRID_IMPORT_POWER,
        HaState,
    )
    from energy_optimizer.store import EvTelemetry, Price, Run, Telemetry
    from ha_emulator import EmulatedHa
    from test_battery_control_loop import _service, _settings

    service = _service(_settings(
        mode="control", battery_control_enabled=True, ev_control_enabled=True,
    ))
    now = dt.datetime(2026, 9, 12, 14, tzinfo=dt.UTC)
    switch = service.settings.ev_switch_entity
    ha = EmulatedHa(states={
        switch: HaState(switch, "off", now, {}, last_changed=now - dt.timedelta(hours=2)),
        ENTITY_CONSUMED_POWER: HaState(ENTITY_CONSUMED_POWER, "1", now, {}),
        ENTITY_GRID_IMPORT_POWER: HaState(ENTITY_GRID_IMPORT_POWER, "1", now, {}),
        ENTITY_GRID_EXPORT_POWER: HaState(ENTITY_GRID_EXPORT_POWER, "0", now, {}),
    })
    monkeypatch.setattr("energy_optimizer.battery_loop.HaClient", lambda *a, **k: nullcontext(ha))
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    with service.store.session() as session:
        session.add(Telemetry(ts=now, soc_pct=90 if export else 20, pv_kw=0, load_kw=1,
                              grid_import_kw=1, grid_export_kw=0, batt_charge_kw=0,
                              batt_discharge_kw=0, stale=False))
        session.add(EvTelemetry(ts=now, soc_pct=1, charging_status="3", switch_on=False,
                                power_kw=0, stale=False, fault=False))
        for i in range(8):
            price = (3 if i == 0 else 0.2) if export else (0.2 if i == 0 else 3)
            session.add(Price(interval_start=now + dt.timedelta(hours=i), buy_gross=price,
                              full_price=price, sell_gross=price if export else 0.1, source="api"))

    async def forecast(at, prices):
        starts = [t for t, _ in service._interval_grid(prices, at)]
        return ({t: 0 for t in starts}, {t: 0.25 for t in starts}, "ok", "ok", 1, {}, {})

    async def watchdog(at):
        return True, "ok"

    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    monkeypatch.setattr(service, "_watchdog_health", watchdog)
    run_id = await service.run_optimise()
    with service.store.session() as session:
        run = session.get(Run, run_id)
        assert run.status == "ok", run.safety
        assert '"status": "unavailable"' in run.safety
    intent, source, start, age = service.build_battery_control_intent(now)
    assert intent.export if export else intent.grid_charge
    report, _ = await service._evaluate_battery_authorization(
        intent, now=now, interval_start=start, plan_age=age,
        lease_held=True, shadow=False, source_run_id=source,
    )
    assert report.control_authorized, report.control_blockers


@pytest.mark.parametrize("covered", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_load_baseline_subtracts_measured_ev_and_rejects_missing_coverage(covered, enabled):
    from energy_optimizer.store import EvTelemetry, PstrykMeterInterval, Telemetry
    from test_battery_control_loop import _service, _settings

    service = _service(_settings(ev_control_enabled=enabled))
    now = dt.datetime(2026, 9, 12, 14, tzinfo=dt.UTC)
    start = now - dt.timedelta(hours=1)
    with service.store.session() as session:
        session.add(PstrykMeterInterval(
            interval_start=start, interval_end=now, import_kwh=2, export_kwh=0,
        ))
        for i in range(4):
            ts = start + dt.timedelta(minutes=15*i)
            session.add(Telemetry(
                ts=ts, pv_kw=0, batt_charge_kw=0, batt_discharge_kw=0, stale=False,
            ))
            if covered:
                session.add(EvTelemetry(ts=ts, power_kw=1.8, stale=False))
    samples, diagnostics = service._load_history(now)
    if covered:
        assert len(samples) == 1
        assert samples[0].load_kw == pytest.approx(0.2)
    else:
        assert samples == []
        assert diagnostics["rejected_hours"]["missing_ev_coverage"] == 1


@pytest.mark.parametrize("final_optimal", [False, True])
def test_timeout_restriction_requires_a_new_optimal_battery_solution(final_optimal):
    class InterruptedSolver(pulp.HiGHS):
        calls = 0

        def actualSolve(self, problem, **kwargs):
            result = super().actualSolve(problem, **kwargs)
            self.calls += 1
            if self.calls == 2 or (self.calls == 3 and not final_optimal):
                result.status = pulp.LpSolveStatus.TimeLimit
                result.has_solution = True
            return result

    solver = InterruptedSolver(msg=False, timeLimit=10)
    slots = [interval(i, ev_available=True, ev_readiness_active=True) for i in range(3)]
    result = optimise_modes(slots, 2, joint(ev_minimum_ac_kwh=1.8), solver=solver)
    assert solver.calls == 3
    assert result.ev_schedule_fixed_after_timeout
    assert result.diagnostics["optimality_scope"] == "battery_with_feasible_ev_fixed"
    stages = result.diagnostics["stages"]
    assert [stage["name"] for stage in stages] == ["readiness", "economic", "fixed_ev_recovery"]
    assert stages[1]["solution_status"] == "Solution Found"
    assert all(stage["solver_version"] for stage in stages)
    assert all(stage["variables"] > 0 and stage["elapsed_ms"] >= 0 for stage in stages)
    if final_optimal:
        assert result.status == "optimal"
        assert result.steps[0].ev_charge_kwh >= 1.8 - 1e-6
    else:
        assert result.status == "feasible_timeout"
        assert result.steps == []


def test_recovery_after_window_end_is_reported_as_at_risk():
    s = Settings()
    now = dt.datetime(2026, 9, 12, 15, tzinfo=dt.UTC)  # 17:00 Warsaw
    req = build_ev_requirements(40, now, [], s)
    from types import SimpleNamespace

    step = SimpleNamespace(interval_start="2026-09-12T18:00:00+00:00",
                           dt_hours=1, ev_charge_kwh=req.minimum_ac_kwh)
    commitment = ev_commitment(req, [step], s, now, available=True)
    assert commitment["status"] == "at_risk"
    assert commitment["shortfall_ac_kwh"] == pytest.approx(req.minimum_ac_kwh)


async def test_ev_start_reserves_the_active_battery_command_not_just_measured_import(monkeypatch):
    from sqlalchemy import select

    from energy_optimizer.action_domain import ActionKind
    from energy_optimizer.store import EvControlStatus, EvTelemetry, PlanStep, Telemetry
    from test_battery_control_loop import _seed_active_action, _seed_plan, _service, _settings

    service = _service(_settings(
        mode="control", battery_control_enabled=True, ev_control_enabled=True, ha_token="dummy",
    ))
    now = dt.datetime(2026, 9, 12, 14, tzinfo=dt.UTC)
    _seed_plan(service, now)
    _seed_active_action(service, now, kind=ActionKind.GRID_CHARGE, requested_power_kw=8)
    service.ev_grid_connection_status = "On Grid"
    service.ev_grid_connection_sampled_at = now
    with service.store.session() as session:
        session.execute(select(PlanStep)).scalar_one().ev_planned_on = True
        session.add(Telemetry(ts=now, load_kw=4, pv_kw=0, grid_import_kw=4,
                              grid_export_kw=0, stale=False))
        session.add(EvTelemetry(ts=now, soc_pct=40, charging_status="2", switch_on=False,
                                switch_changed=now - dt.timedelta(minutes=30), power_kw=0,
                                fault=False, stale=False))

    def unexpected_io(*args, **kwargs):
        pytest.fail("exhausted headroom must prevent relay I/O")

    monkeypatch.setattr("energy_optimizer.service.HaClient", unexpected_io)
    await service.control_ev_charging(now)
    with service.store.session() as session:
        decision = session.get(EvControlStatus, "current")
        assert not decision.desired_on
        assert "headroom exhausted" in decision.reason


async def test_ev_changes_replan_once_and_unchanged_samples_do_not(monkeypatch):
    from energy_optimizer.scheduler import build_scheduler
    from test_battery_control_loop import _service, _settings

    service = _service(_settings(ev_control_enabled=True))
    signature = ["unplugged"]
    plans = []

    async def no_op(*args, **kwargs):
        pass

    async def plan(*, prepare):
        await prepare()
        plans.append(tuple(signature))

    monkeypatch.setattr(service, "collect_ev_telemetry", no_op)
    monkeypatch.setattr(service, "control_ev_charging", no_op)
    monkeypatch.setattr(service, "control_battery", no_op)
    monkeypatch.setattr(service, "run_optimise", plan)
    monkeypatch.setattr(service, "ev_planning_signature", lambda: tuple(signature))
    scheduler = build_scheduler(service)
    tick = scheduler.get_job("ev_control").func
    await tick()
    await tick()
    signature[0] = "connected"
    await tick()
    await tick()
    assert plans == [("unplugged",), ("connected",)]


async def test_manual_charge_start_and_stop_replan_while_relay_automation_is_disabled(
    settings, store, monkeypatch,
):
    from energy_optimizer.scheduler import build_scheduler
    from energy_optimizer.service import Service
    from energy_optimizer.store import EvTelemetry

    now = dt.datetime(2026, 10, 16, 8, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    service = Service(settings, store)
    plans = []

    async def no_op(*args, **kwargs):
        pass

    async def plan(*, prepare):
        await prepare()
        plans.append(service.ev_planning_signature())

    monkeypatch.setattr(service, "collect_ev_telemetry", no_op)
    monkeypatch.setattr(service, "control_battery", no_op)
    monkeypatch.setattr(service, "run_optimise", plan)
    tick = build_scheduler(service).get_job("ev_control").func
    for power in (0, 1.8, 1.79, 0, 0):
        with store.session() as session:
            session.merge(EvTelemetry(
                ts=now, soc_pct=40, power_kw=power, charging_status="2", switch_on=True,
                stale=False, fault=False,
            ))
        await tick()
    assert plans == [("observed_load", False), ("observed_load", True), ("observed_load", False)]
