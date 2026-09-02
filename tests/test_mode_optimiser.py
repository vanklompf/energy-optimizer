from __future__ import annotations

import asyncio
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


def test_native_transition_charges_surplus_and_exports_remainder() -> None:
    result = predict_transition(
        soc_start_kwh=9.5,
        net_demand_kwh=-2.0,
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
        dt_hours=1.0,
        mode=Mode.LOCAL_MSC,
        commanded_battery_kwh=0.0,
        params=params(),
    )
    assert result.soc_kwh_end == 2.0
    assert result.grid_import_kwh == pytest.approx(5.0 - math.sqrt(0.9))


def test_native_spill_penalty_is_not_reported_as_economic_cost() -> None:
    result = optimise_modes(
        [interval(0, pv_energy_kwh=5.0, price_is_real=False)],
        9.8,
        params(export_enabled=False, grid_charge_enabled=False),
    )
    assert result.status == "optimal"
    assert result.steps[0].mode is Mode.LOCAL_MSC
    assert result.objective_pln == pytest.approx(result.steps[0].expected_cost_pln)


async def test_bounded_solver_keeps_event_loop_responsive(monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()

    def blocking_solve(intervals, soc_start_kwh, optimiser_params, *, solver):
        assert solver.timeLimit == SOLVER_TIME_LIMIT_SECONDS
        assert solver.optionsDict["threads"] == 1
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


def test_integer_feasible_solution_is_rejected_for_control(monkeypatch) -> None:
    def report_timed_out_incumbent(problem, solver) -> int:
        problem.status = pulp.LpStatusOptimal
        problem.sol_status = pulp.LpSolutionIntegerFeasible
        return problem.status

    monkeypatch.setattr(pulp.LpProblem, "solve", report_timed_out_incumbent)

    result = optimise_modes(
        [interval(0)],
        2.0,
        params(),
        solver=pulp.PULP_CBC_CMD(msg=False, timeLimit=60),
    )

    assert result.status == "feasible_timeout"
    assert result.objective_pln is None
    assert result.steps == []
    assert result.termination_status == "stopped"
    assert result.solution_status == "Solution Found"
    assert result.configured_time_limit_seconds == 60.0


def test_transition_respects_site_limit_and_reports_shortfall() -> None:
    result = predict_transition(
        soc_start_kwh=2.0,
        net_demand_kwh=5.0,
        dt_hours=1.0,
        mode=Mode.LOCAL_MSC,
        commanded_battery_kwh=0.0,
        params=params(site_import_limit_kw=2.0),
    )
    assert result.grid_import_kwh == 2.0
    assert result.spill_kwh == 3.0


def test_transition_rejects_zero_duration() -> None:
    with pytest.raises(ValueError, match="positive"):
        predict_transition(
            soc_start_kwh=2.0,
            net_demand_kwh=0.0,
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
    assert step.grid_export_kwh == pytest.approx(2.0)
    assert step.soc_kwh_end >= 2.0 - 1e-6


def test_transition_export_capacity_is_not_reduced_by_inverter_rating() -> None:
    result = predict_transition(
        soc_start_kwh=9.0,
        net_demand_kwh=-3.0,
        dt_hours=1.0,
        mode=Mode.EXPORT,
        commanded_battery_kwh=0.0,
        params=params(site_export_limit_kw=2.0, inverter_limit_kw=1.5),
    )

    assert result.grid_export_kwh == pytest.approx(2.0)
    assert result.spill_kwh == pytest.approx(1.0)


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
