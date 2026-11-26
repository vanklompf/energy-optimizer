from __future__ import annotations

import asyncio
import datetime as dt
import math
import threading

import pulp
import pytest

from energy_optimizer.mode_optimiser import (
    SOLVER_TIME_LIMIT_SECONDS,
    Mode,
    ModeIntervalInput,
    ModeOptimiserParams,
    optimise_modes,
    optimise_modes_bounded,
    predict_transition,
    terminal_salvage_price,
)


def params(**overrides: object) -> ModeOptimiserParams:
    values: dict[str, object] = {
        "pv_lat": 0.0,
        "pv_lon": 0.0,
        "battery_capacity_kwh": 10.0,
        "soc_min_kwh": 2.0,
        "battery_hard_min_kwh": 0.0,
        "soc_max_kwh": 9.8,
        "max_charge_kw": 5.0,
        "max_discharge_kw": 5.0,
        "eta_charge": math.sqrt(0.9),
        "eta_discharge": math.sqrt(0.9),
        "site_import_limit_kw": 14.0,
        "site_export_limit_kw": 14.0,
        "inverter_limit_kw": None,
        "degradation_cost_pln_per_kwh": 0.05,
    }
    values.update(overrides)
    return ModeOptimiserParams(**values)  # type: ignore[arg-type]


def interval(index: int, **overrides: object) -> ModeIntervalInput:
    values: dict[str, object] = {
        "interval_start": f"2026-08-01T{index:02d}:00:00+00:00",
        "dt_hours": 1.0,
        "pv_energy_kwh": 0.0,
        "load_energy_kwh": 0.0,
        "buy_price": 1.0,
        "sell_price": 0.5,
    }
    values.update(overrides)
    return ModeIntervalInput(**values)  # type: ignore[arg-type]


def test_legacy_never_plans_daylight_charge_when_pv_was_suppressed():
    result = optimise_modes([
        interval(12, buy_price=-1, pv_energy_kwh=0),
        interval(13, load_energy_kwh=4, buy_price=5),
    ], 2, params(export_enabled=False))
    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.LOCAL_MSC


def test_legacy_transition_does_not_credit_suppressed_pv():
    result = predict_transition(
        soc_start_kwh=2, net_demand_kwh=1, pv_energy_kwh=1,
        dt_hours=1, mode=Mode.GRID_CHARGE, commanded_battery_kwh=2,
        params=params(),
    )
    assert result.grid_import_kwh == pytest.approx(2 + 2 / math.sqrt(0.9))
    assert result.pv_clipped_kwh == pytest.approx(1)


def test_verified_pv_first_mixed_sources_obey_conservative_import_headroom():
    p = params(charge_strategy="pv_first", pv_first_verified=True,
               site_import_limit_kw=5, inverter_limit_kw=4, export_enabled=False)
    result = optimise_modes([
        interval(12, pv_energy_kwh=2, load_energy_kwh=1, buy_price=-1),
        interval(13, load_energy_kwh=4, buy_price=5),
    ], 2, p)
    assert result.status == "optimal"
    first = result.steps[0]
    assert first.mode is Mode.GRID_CHARGE
    assert first.commanded_battery_kwh <= 4 * p.eta_charge + 1e-6
    replay = predict_transition(soc_start_kwh=2, net_demand_kwh=-1, pv_energy_kwh=2,
                                dt_hours=1, mode=first.mode,
                                commanded_battery_kwh=first.commanded_battery_kwh, params=p)
    assert replay.grid_import_kwh == pytest.approx(first.grid_import_kwh)
    assert first.commanded_battery_kwh > 2 * p.eta_charge


@pytest.mark.parametrize("pv_kw", [0, 1, 3])
def test_normal_charge_ceiling_matches_planner_and_replay_with_pv(pv_kw):
    expected_kw = 6.6 * math.sqrt(0.9)
    p = params(
        battery_capacity_kwh=18.08, soc_max_kwh=18.08, max_charge_kw=8.8,
        inverter_limit_kw=6.6, charge_strategy="pv_first", pv_first_verified=True,
        pv_first_night_verified=True, export_enabled=False,
    )
    first = interval(12, dt_hours=0.25, pv_energy_kwh=pv_kw * 0.25,
                     load_energy_kwh=0.3 * 0.25, buy_price=-1)
    result = optimise_modes([first, interval(13, load_energy_kwh=4, buy_price=5)], 2, p)
    assert result.status == "optimal"
    step = result.steps[0]
    assert step.mode is Mode.GRID_CHARGE
    assert step.battery_charge_kwh / 0.25 == pytest.approx(expected_kw, abs=1e-5)
    replay = predict_transition(
        soc_start_kwh=2, net_demand_kwh=first.load_energy_kwh-first.pv_energy_kwh,
        pv_energy_kwh=first.pv_energy_kwh, dt_hours=0.25, mode=Mode.GRID_CHARGE,
        commanded_battery_kwh=8.8 * 0.25, params=p,
    )
    assert replay.battery_charge_kwh == pytest.approx(step.battery_charge_kwh, abs=1e-5)
    assert replay.grid_import_kwh == pytest.approx(step.grid_import_kwh, abs=1e-5)
    # Native solar charging is not throttled by the conservative AC charge clamp.
    native = predict_transition(
        soc_start_kwh=2, net_demand_kwh=-8, pv_energy_kwh=8, dt_hours=1,
        mode=Mode.LOCAL_MSC, commanded_battery_kwh=0, params=p,
    )
    assert native.battery_charge_kwh > 4.5


@pytest.mark.parametrize("verified,soc,pv", [(False, 2, 1), (True, 9.7, 2), (True, 2, 8)])
def test_pv_first_replay_uses_native_outside_verified_region(verified, soc, pv):
    p = params(charge_strategy="pv_first", pv_first_verified=verified)
    actual = predict_transition(soc_start_kwh=soc, net_demand_kwh=1-pv,
                                pv_energy_kwh=pv, dt_hours=1, mode=Mode.GRID_CHARGE,
                                commanded_battery_kwh=2, params=p)
    native = predict_transition(soc_start_kwh=soc, net_demand_kwh=1-pv,
                                pv_energy_kwh=pv, dt_hours=1, mode=Mode.LOCAL_MSC,
                                commanded_battery_kwh=0, params=p)
    assert actual == native


def test_native_transition_charges_surplus_and_exports_remainder() -> None:
    result = predict_transition(
        soc_start_kwh=9.5,
        net_demand_kwh=-2.0,
        pv_energy_kwh=2.0,
        dt_hours=1.0,
        mode=Mode.LOCAL_MSC,
        commanded_battery_kwh=0.0,
        params=params(),
    )
    assert result.soc_kwh_end == pytest.approx(9.8)
    assert result.battery_charge_kwh == pytest.approx(0.3)
    assert result.grid_export_kwh == pytest.approx(2.0 - 0.3 / math.sqrt(0.9))
    assert result.grid_import_kwh == 0.0


def test_native_transition_discharges_only_to_operating_reserve() -> None:
    result = predict_transition(
        soc_start_kwh=3.0,
        net_demand_kwh=5.0,
        pv_energy_kwh=0.0,
        dt_hours=1.0,
        mode=Mode.LOCAL_MSC,
        commanded_battery_kwh=0.0,
        params=params(),
    )
    assert result.soc_kwh_end == 2.0
    assert result.grid_import_kwh == pytest.approx(5.0 - math.sqrt(0.9))


def test_native_saturation_is_not_an_economic_cost() -> None:
    result = optimise_modes(
        [interval(0, pv_energy_kwh=5.0, price_is_real=False)],
        9.8,
        params(export_enabled=False, grid_charge_enabled=False),
    )
    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.LOCAL_MSC
    assert result.objective_pln == pytest.approx(result.steps[0].expected_cost_pln)


def test_optional_ev_terminal_target_can_make_native_dispatch_infeasible() -> None:
    from dataclasses import replace

    inputs = [
        interval(0, pv_energy_kwh=4.0, ev_available=True),
        interval(1, load_energy_kwh=1.0, ev_available=False),
    ]
    p = params(
        ev_charge_power_kw=1.8, ev_target_slots=1,
        ev_opportunistic_terminal_soc_kwh=9.5,
        export_enabled=False, grid_charge_enabled=False,
    )
    assert optimise_modes(inputs, 9.8, p).status == "infeasible"
    recovered = optimise_modes(inputs, 9.8, replace(p, ev_target_slots=0))
    assert recovered.status == "optimal"
    assert all(step.ev_charge_kwh == 0 for step in recovered.steps)
    assert all(step.mode is Mode.LOCAL_MSC for step in recovered.steps)


@pytest.mark.parametrize("sell_price", [0.0, -1.0])
def test_full_battery_does_not_export_to_avoid_native_saturation(sell_price: float) -> None:
    result = optimise_modes(
        [interval(0, pv_energy_kwh=1.0, sell_price=sell_price)],
        9.8,
        params(eta_charge=1.0, eta_discharge=1.0),
        solver=pulp.COIN_CMD(msg=False, timeLimit=10, gapRel=0, gapAbs=0),
    )

    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.LOCAL_MSC
    assert result.steps[0].battery_discharge_kwh == 0.0
    assert result.steps[0].grid_export_kwh == pytest.approx(1.0)
    assert result.objective_pln == pytest.approx(-sell_price)
    assert result.incumbent_objective_pln == pytest.approx(result.objective_pln)


def test_empty_battery_does_not_charge_to_avoid_native_shortfall() -> None:
    result = optimise_modes(
        [interval(0, load_energy_kwh=1.0, sell_price=0.0), interval(1, sell_price=0.0)],
        2.0,
        params(eta_charge=1.0, eta_discharge=1.0),
        solver=pulp.COIN_CMD(msg=False, timeLimit=10, gapRel=0, gapAbs=0),
    )

    assert result.status == "optimal"
    assert all(step.mode is Mode.LOCAL_MSC for step in result.steps)
    assert result.steps[-1].soc_kwh_end == pytest.approx(2.0)
    assert result.objective_pln == pytest.approx(1.0)


@pytest.mark.parametrize("soc_start_kwh", [1.0, 2.0, 5.0, 9.8])
@pytest.mark.parametrize("buy_price,sell_price", [(-2.0, -3.0), (5.0, 4.0)])
def test_local_dispatch_matches_native_transition_regardless_of_prices(
    soc_start_kwh: float, buy_price: float, sell_price: float
) -> None:
    inputs = [
        interval(
            i,
            load_energy_kwh=load,
            pv_energy_kwh=pv,
            buy_price=buy_price,
            sell_price=sell_price,
        )
        for i, (load, pv) in enumerate([(2.0, 0.0), (0.0, 7.0), (0.0, 7.0), (7.0, 0.0)])
    ]
    p = params(grid_charge_enabled=False, export_enabled=False)
    result = optimise_modes(inputs, soc_start_kwh, p)

    assert result.status == "optimal"
    soc = soc_start_kwh
    for input_step, step in zip(inputs, result.steps, strict=True):
        native = predict_transition(
            soc_start_kwh=soc,
            net_demand_kwh=input_step.load_energy_kwh - input_step.pv_energy_kwh,
            pv_energy_kwh=input_step.pv_energy_kwh,
            dt_hours=input_step.dt_hours,
            mode=Mode.LOCAL_MSC,
            commanded_battery_kwh=0.0,
            params=p,
        )
        assert step.battery_charge_kwh == pytest.approx(native.battery_charge_kwh, abs=1e-6)
        assert step.battery_discharge_kwh == pytest.approx(native.battery_discharge_kwh, abs=1e-6)
        assert step.grid_import_kwh == pytest.approx(native.grid_import_kwh, abs=1e-6)
        assert step.grid_export_kwh == pytest.approx(native.grid_export_kwh, abs=1e-6)
        assert step.soc_kwh_end == pytest.approx(native.soc_kwh_end, abs=1e-6)
        soc = native.soc_kwh_end


async def test_daily_plan_with_production_solver_matches_native_dispatch() -> None:
    start = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
    inputs = [
        ModeIntervalInput(
            interval_start=(start + dt.timedelta(minutes=15 * i)).isoformat(),
            dt_hours=0.25,
            pv_energy_kwh=max(0.0, math.sin(math.pi * (i / 4 - 6) / 12)) * 1.5,
            load_energy_kwh=0.25 if i < 68 else 0.5,
            buy_price=0.3 if i < 24 else 1.5 if 68 <= i < 84 else 0.8,
            sell_price=1.0 if 68 <= i < 84 else 0.1,
        )
        for i in range(96)
    ]
    p = params(terminal_soc_salvage_auto=True, fixed_activation_cost_pln=0.05)

    result = await optimise_modes_bounded(inputs, 5.0, p)

    assert result.status == "optimal"
    assert len(result.steps) == len(inputs)
    soc = 5.0
    for input_step, step in zip(inputs, result.steps, strict=True):
        physical = predict_transition(
            soc_start_kwh=soc,
            net_demand_kwh=input_step.load_energy_kwh - input_step.pv_energy_kwh,
            pv_energy_kwh=input_step.pv_energy_kwh,
            dt_hours=input_step.dt_hours,
            mode=step.mode,
            commanded_battery_kwh=step.commanded_battery_kwh,
            params=p,
        )
        assert step.battery_charge_kwh == pytest.approx(physical.battery_charge_kwh, abs=1e-5)
        assert step.battery_discharge_kwh == pytest.approx(physical.battery_discharge_kwh, abs=1e-5)
        assert step.grid_import_kwh == pytest.approx(physical.grid_import_kwh, abs=1e-5)
        assert step.grid_export_kwh == pytest.approx(physical.grid_export_kwh, abs=1e-5)
        assert step.soc_kwh_end == pytest.approx(physical.soc_kwh_end, abs=1e-5)
        soc = physical.soc_kwh_end


async def test_bounded_solver_keeps_event_loop_responsive(monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()

    def blocking_solve(intervals, soc_start_kwh, optimiser_params, *, solver):
        assert isinstance(solver, pulp.HiGHS)
        assert solver.timeLimit == SOLVER_TIME_LIMIT_SECONDS
        assert solver.threads == 1
        started.set()
        assert release.wait(timeout=1)
        return "result"

    monkeypatch.setattr(
        "energy_optimizer.mode_optimiser.optimise_modes",
        blocking_solve,
    )
    task = asyncio.create_task(optimise_modes_bounded([interval(0)], 2.0, params()))
    assert await asyncio.to_thread(started.wait, 1)

    await asyncio.sleep(0)
    assert not task.done()

    release.set()
    assert await task == "result"


async def test_bounded_solver_falls_back_to_cbc_when_highs_is_unavailable(monkeypatch) -> None:
    def unavailable(self) -> bool:
        return False

    def solve(intervals, soc_start_kwh, optimiser_params, *, solver):
        assert isinstance(solver, pulp.COIN_CMD)
        assert solver.timeLimit == SOLVER_TIME_LIMIT_SECONDS
        assert solver.optionsDict["threads"] == 1
        assert solver.optionsDict["gapRel"] == 0
        assert solver.optionsDict["gapAbs"] == 0
        return "result"

    monkeypatch.setattr(pulp.HiGHS, "available", unavailable)
    monkeypatch.setattr("energy_optimizer.mode_optimiser.optimise_modes", solve)

    assert await optimise_modes_bounded([interval(0)], 2.0, params()) == "result"


def test_integer_feasible_solution_is_rejected_for_control(monkeypatch) -> None:
    def report_timed_out_incumbent(problem, solver) -> pulp.LpSolveStats:
        return pulp.LpSolveStats(status=pulp.LpSolveStatus.TimeLimit, has_solution=True)

    monkeypatch.setattr(pulp.LpProblem, "solve", report_timed_out_incumbent)

    result = optimise_modes(
        [interval(0)],
        2.0,
        params(),
        solver=pulp.COIN_CMD(msg=False, timeLimit=60),
    )

    assert result.status == "feasible_timeout"
    assert result.objective_pln is None
    assert result.steps == []
    assert result.termination_status == "time_limit"
    assert result.solution_status == "Solution Found"
    assert result.configured_time_limit_seconds == 60.0


def test_transition_respects_site_limit_and_reports_shortfall() -> None:
    with pytest.raises(ValueError, match="unserved demand"):
        predict_transition(
            soc_start_kwh=2.0,
            net_demand_kwh=5.0,
            pv_energy_kwh=0.0,
            dt_hours=1.0,
            mode=Mode.LOCAL_MSC,
            commanded_battery_kwh=0.0,
            params=params(site_import_limit_kw=2.0),
        )


def test_transition_rejects_zero_duration() -> None:
    with pytest.raises(ValueError, match="positive"):
        predict_transition(
            soc_start_kwh=2.0,
            net_demand_kwh=0.0,
            pv_energy_kwh=0.0,
            dt_hours=0.0,
            mode=Mode.LOCAL_MSC,
            commanded_battery_kwh=0.0,
            params=params(),
        )


def test_profitable_grid_charge_then_export_across_horizon() -> None:
    inputs = [
        interval(0, buy_price=0.1, sell_price=0.0),
        interval(1, buy_price=0.5, sell_price=0.2),
        interval(2, buy_price=2.0, sell_price=2.0),
    ]
    result = optimise_modes(inputs, 2.0, params())
    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.GRID_CHARGE
    assert result.steps[2].mode is Mode.EXPORT


def test_unprofitable_spread_rejected_after_costs_and_margins() -> None:
    inputs = [interval(0, buy_price=0.5), interval(1, sell_price=0.7)]
    result = optimise_modes(
        inputs,
        2.0,
        params(grid_charge_margin_pln_kwh=0.3, minimum_export_spread_pln_kwh=0.3),
    )
    assert result.status == "optimal"
    assert all(step.mode is Mode.LOCAL_MSC for step in result.steps)


def test_negative_prices_never_create_import_export_loop() -> None:
    inputs = [
        interval(0, buy_price=-1.0, sell_price=-2.0),
        interval(1, buy_price=1.0, sell_price=2.0),
    ]
    result = optimise_modes(inputs, 5.0, params())
    assert result.status == "optimal"
    for step in result.steps:
        assert not (step.grid_import_kwh > 1e-6 and step.grid_export_kwh > 1e-6)
        assert not (step.battery_charge_kwh > 1e-6 and step.battery_discharge_kwh > 1e-6)


def test_export_respects_reserve_and_commissioned_site_limit() -> None:
    result = optimise_modes(
        [interval(0, sell_price=10.0)],
        9.0,
        params(site_export_limit_kw=2.0, inverter_limit_kw=1.5),
    )
    step = result.steps[0]
    assert step.mode is Mode.EXPORT
    assert step.grid_export_kwh == pytest.approx(1.5)
    assert step.soc_kwh_end >= 2.0 - 1e-6


def test_transition_export_capacity_respects_inverter_rating() -> None:
    result = predict_transition(
        soc_start_kwh=9.0,
        net_demand_kwh=-3.0,
        pv_energy_kwh=3.0,
        dt_hours=1.0,
        mode=Mode.EXPORT,
        commanded_battery_kwh=0.0,
        params=params(site_export_limit_kw=2.0, inverter_limit_kw=1.5),
    )

    assert result.grid_export_kwh == pytest.approx(1.5)
    assert result.pv_clipped_kwh == pytest.approx(1.5)
    assert result.spill_kwh == 0.0


def test_recovered_below_reserve_energy_cannot_be_spent_below_reserve() -> None:
    result = optimise_modes(
        [
            interval(0, buy_price=-2.0),
            interval(1, load_energy_kwh=5.0, buy_price=5.0, sell_price=0.0),
        ],
        1.0,
        params(terminal_soc_salvage_auto=True),
    )
    assert result.status == "optimal"
    assert result.steps[0].soc_kwh_end > 2.0
    assert result.steps[1].soc_kwh_end >= 2.0 - 1e-6


def test_export_mode_produces_actionable_meter_effect() -> None:
    result = optimise_modes(
        [interval(0, load_energy_kwh=2.0, sell_price=10.0)],
        9.0,
        params(minimum_meter_effect_power_kw=0.5),
    )
    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.EXPORT
    assert result.steps[0].grid_export_kwh >= 0.5 - 1e-6


def test_fixed_activation_cost_suppresses_marginal_export() -> None:
    inputs = [interval(0, sell_price=0.1)]

    without_fixed_cost = optimise_modes(
        inputs,
        2.6,
        params(fixed_activation_cost_pln=0.0),
    )
    with_fixed_cost = optimise_modes(
        inputs,
        2.6,
        params(fixed_activation_cost_pln=0.10),
    )

    assert without_fixed_cost.steps[0].mode is Mode.EXPORT
    assert with_fixed_cost.steps[0].mode is Mode.LOCAL_MSC


def test_fixed_activation_cost_is_charged_once_for_contiguous_export_session() -> None:
    result = optimise_modes(
        [interval(0, sell_price=10.0), interval(1, sell_price=10.0)],
        9.0,
        params(
            eta_charge=1.0,
            eta_discharge=1.0,
            degradation_cost_pln_per_kwh=0.0,
            activation_margin_pln_kwh=0.0,
            minimum_export_spread_pln_kwh=0.0,
            fixed_activation_cost_pln=0.10,
        ),
    )

    assert result.status == "optimal"
    assert [step.mode for step in result.steps] == [Mode.EXPORT, Mode.EXPORT]
    economic_cost_without_activation = sum(
        -step.grid_export_kwh * 10.0 for step in result.steps
    )
    assert result.objective_pln == pytest.approx(economic_cost_without_activation + 0.10)
    assert sum(step.expected_cost_pln for step in result.steps) == pytest.approx(
        result.objective_pln
    )


def test_fixed_activation_cost_is_charged_again_after_local_interval() -> None:
    inputs = [
        interval(0, sell_price=10.0),
        interval(1, sell_price=0.0, price_is_real=False),
        interval(2, sell_price=10.0),
    ]
    result = optimise_modes(
        inputs,
        9.0,
        params(
            eta_charge=1.0,
            eta_discharge=1.0,
            degradation_cost_pln_per_kwh=0.0,
            activation_margin_pln_kwh=0.0,
            minimum_export_spread_pln_kwh=0.0,
            fixed_activation_cost_pln=0.10,
        ),
    )

    assert result.status == "optimal"
    assert [step.mode for step in result.steps] == [
        Mode.EXPORT,
        Mode.LOCAL_MSC,
        Mode.EXPORT,
    ]
    economic_cost_without_activation = sum(
        -step.grid_export_kwh * input_step.sell_price
        for step, input_step in zip(result.steps, inputs, strict=True)
    )
    assert result.objective_pln == pytest.approx(economic_cost_without_activation + 0.20)


def test_grid_charge_requires_later_real_price() -> None:
    result = optimise_modes(
        [interval(0, buy_price=-2.0), interval(1, buy_price=2.0, price_is_real=False)],
        2.0,
        params(),
    )
    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.LOCAL_MSC


def test_ev_minimum_and_opportunistic_slots() -> None:
    inputs = [
        interval(
            i,
            pv_energy_kwh=4.0,
            load_energy_kwh=1.0,
            ev_available=True,
            ev_required_soon=i == 0,
        )
        for i in range(2)
    ]
    result = optimise_modes(
        inputs,
        2.0,
        params(ev_charge_power_kw=2.0, ev_minimum_slots=1, ev_target_slots=2),
    )
    assert result.status == "optimal"
    assert sum(step.ev_minimum_charge_kwh > 0 for step in result.steps) == 1
    assert sum(step.ev_opportunistic_charge_kwh > 0 for step in result.steps) == 1
    assert all(
        step.grid_import_kwh == 0
        for step in result.steps
        if step.ev_opportunistic_charge_kwh > 0
    )


def test_ev_slots_are_fixed_before_the_milp() -> None:
    inputs = [
        interval(
            i,
            buy_price=2.0 if i else 0.2,
            ev_available=True,
            ev_required_soon=True,
        )
        for i in range(8)
    ]
    result = optimise_modes(
        inputs,
        8.0,
        params(ev_charge_power_kw=2.0, ev_minimum_slots=1, ev_target_slots=1),
    )
    assert result.status == "optimal"
    charged = [step.interval_start for step in result.steps if step.ev_minimum_charge_kwh > 0]
    assert charged == [inputs[0].interval_start]
    assert all(step.ev_opportunistic_charge_kwh == 0 for step in result.steps)


def test_terminal_salvage_uses_only_real_prices() -> None:
    value = terminal_salvage_price(
        params(terminal_soc_salvage_auto=True),
        [interval(0, buy_price=1.0), interval(1, buy_price=-5.0, price_is_real=False)],
    )
    assert value == pytest.approx(math.sqrt(0.9) - 0.05)


def test_partial_interval_uses_its_actual_duration() -> None:
    result = optimise_modes(
        [interval(0, dt_hours=0.1, sell_price=10.0)],
        9.0,
        params(max_discharge_kw=2.0),
    )
    assert result.status == "optimal"
    assert result.steps[0].battery_discharge_kwh <= 0.2 + 1e-6


@pytest.mark.parametrize("soc_start", [2.0, 15.0, 20.0])
@pytest.mark.parametrize("load,pv", [(12.0, 0.0), (12.0, 3.0), (12.0, 8.0),
                                          (1.0, 12.0), (0.0, 20.0)])
@pytest.mark.parametrize("sell", [-2.0, 2.0])
def test_independent_limits_native_matches_simulation(soc_start, load, pv, sell) -> None:
    p = params(
        battery_capacity_kwh=20.0, soc_max_kwh=20.0,
        max_charge_kw=8.8, max_discharge_kw=9.6,
        site_import_limit_kw=14.0, site_export_limit_kw=6.6, inverter_limit_kw=6.6,
        grid_charge_enabled=False, export_enabled=False,
    )
    result = optimise_modes([interval(0, load_energy_kwh=load, pv_energy_kwh=pv,
                                      sell_price=sell)], soc_start, p)
    physical = predict_transition(
        soc_start_kwh=soc_start, net_demand_kwh=load-pv, pv_energy_kwh=pv,
        dt_hours=1.0, mode=Mode.LOCAL_MSC, commanded_battery_kwh=0.0, params=p,
    )
    assert result.status == "optimal"
    step = result.steps[0]
    for name in ("battery_charge_kwh", "battery_discharge_kwh", "grid_import_kwh",
                 "grid_export_kwh", "soc_kwh_end"):
        assert getattr(step, name) == pytest.approx(getattr(physical, name), abs=1e-6)
    output = pv - physical.pv_clipped_kwh - step.battery_charge_kwh / p.eta_charge
    output += step.battery_discharge_kwh * p.eta_discharge
    assert abs(output) <= 6.6 + 1e-6
    assert step.grid_import_kwh - step.grid_export_kwh == pytest.approx(load-output)


@pytest.mark.parametrize("load,pv,expected_ac", [(0.0, 0.0, 6.6), (10.0, 0.0, 4.0),
                                                  (10.0, 2.0, 4.0), (2.0, 2.0, 6.6)])
def test_grid_charge_has_independent_site_and_inverter_headroom(load, pv, expected_ac) -> None:
    p = params(
        charge_strategy="pv_first", pv_first_verified=True, pv_first_night_verified=True,
        battery_capacity_kwh=30.0, soc_max_kwh=30.0, max_charge_kw=20.0,
        site_import_limit_kw=14.0, site_export_limit_kw=6.6, inverter_limit_kw=6.6,
    )
    result = optimise_modes([
        interval(0, load_energy_kwh=load, pv_energy_kwh=pv, buy_price=-10.0),
        interval(1, buy_price=0.0, sell_price=0.0),
    ], 2.0, p)
    assert result.status == "optimal"
    step = result.steps[0]
    assert step.mode is Mode.GRID_CHARGE
    assert step.battery_charge_kwh == pytest.approx(expected_ac*p.eta_charge, abs=1e-6)
    physical = predict_transition(
        soc_start_kwh=2.0, net_demand_kwh=load-pv, pv_energy_kwh=pv,
        dt_hours=1.0, mode=step.mode, commanded_battery_kwh=step.commanded_battery_kwh,
        params=p,
    )
    assert step.grid_import_kwh == pytest.approx(physical.grid_import_kwh, abs=1e-6)


def test_export_shares_output_with_pv_before_serving_house() -> None:
    p = params(max_discharge_kw=9.6, inverter_limit_kw=6.6, site_export_limit_kw=6.6)
    result = optimise_modes([interval(0, load_energy_kwh=2.0, pv_energy_kwh=3.0,
                                      sell_price=10.0)], 9.8, p)
    assert result.status == "optimal"
    step = result.steps[0]
    assert step.mode is Mode.EXPORT
    assert step.battery_discharge_kwh * p.eta_discharge == pytest.approx(3.6, abs=1e-6)
    assert step.grid_export_kwh == pytest.approx(4.6)


def test_load_beyond_site_plus_inverter_is_infeasible() -> None:
    result = optimise_modes([interval(0, load_energy_kwh=22.0)], 9.8,
                            params(inverter_limit_kw=6.6, max_discharge_kw=9.6))
    assert result.status == "infeasible"
    assert result.steps == []


def test_pv_clipping_at_site_export_cap_preserves_native_charging() -> None:
    p = params(site_export_limit_kw=1.0, inverter_limit_kw=6.6,
               grid_charge_enabled=False, export_enabled=False)
    result = optimise_modes([interval(0, pv_energy_kwh=10.0, load_energy_kwh=1.0,
                                      sell_price=-10.0)], 8.8, p)
    assert result.status == "optimal"
    step = result.steps[0]
    assert step.battery_charge_kwh == pytest.approx(1.0)
    assert step.grid_export_kwh == pytest.approx(1.0)


def test_ev_and_house_can_import_above_inverter_rating() -> None:
    result = optimise_modes(
        [interval(0, load_energy_kwh=5.0, ev_available=True, ev_required_soon=True)],
        2.0,
        params(inverter_limit_kw=6.6, ev_charge_power_kw=7.0,
               ev_minimum_slots=1, ev_target_slots=1),
    )
    assert result.status == "optimal"
    assert result.steps[0].ev_charge_kwh == 7.0
    assert result.steps[0].grid_import_kwh == 12.0


@pytest.mark.parametrize("soc,max_charge,expected_ac_charge", [
    (5.0, 8.8, 1.4),
    (9.8, 8.8, 0.0),
    (9.3, 8.8, 0.5 / math.sqrt(0.9)),
    (5.0, 0.5, 0.5 / math.sqrt(0.9)),
])
@pytest.mark.parametrize("buy", [-10.0, 10.0])
@pytest.mark.parametrize("load", [7.0, 8.0, 12.0])
def test_native_stores_dc_excess_while_grid_serves_house(
    soc, max_charge, expected_ac_charge, buy, load,
) -> None:
    p = params(inverter_limit_kw=6.6, site_export_limit_kw=6.6,
               max_charge_kw=max_charge, grid_charge_enabled=False, export_enabled=False)
    physical = predict_transition(
        soc_start_kwh=soc, net_demand_kwh=load-8.0, pv_energy_kwh=8.0,
        dt_hours=1.0, mode=Mode.LOCAL_MSC, commanded_battery_kwh=0.0, params=p,
    )
    result = optimise_modes([
        interval(0, load_energy_kwh=load, pv_energy_kwh=8.0, buy_price=buy),
    ], soc, p)
    assert result.status == "optimal"
    step = result.steps[0]
    assert physical.battery_charge_kwh == pytest.approx(expected_ac_charge*p.eta_charge)
    assert physical.battery_discharge_kwh == 0.0
    assert physical.grid_import_kwh == pytest.approx(load-6.6)
    assert physical.pv_clipped_kwh == pytest.approx(1.4-expected_ac_charge)
    for name in ("battery_charge_kwh", "battery_discharge_kwh", "grid_import_kwh",
                 "grid_export_kwh", "soc_kwh_end"):
        assert getattr(step, name) == pytest.approx(getattr(physical, name), abs=1e-6)
