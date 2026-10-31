from __future__ import annotations

import math

import pytest

from energy_optimizer.mode_optimiser import (
    Mode,
    ModeIntervalInput,
    ModeOptimiserParams,
    optimise_modes,
)
from energy_optimizer.replay import ReplayInterval, evaluate_replay


class Decision:
    def __init__(self, mode: Mode, command: float = 0.0) -> None:
        self.mode = mode
        self.commanded_battery_kwh = command
        self.ev_charge_kwh = 0.0


def params(**overrides: object) -> ModeOptimiserParams:
    values: dict[str, object] = dict(
        battery_capacity_kwh=10.0,
        soc_min_kwh=2.0,
        battery_hard_min_kwh=0.0,
        soc_max_kwh=9.8,
        max_charge_kw=5.0,
        max_discharge_kw=5.0,
        eta_charge=math.sqrt(0.9),
        eta_discharge=math.sqrt(0.9),
        site_import_limit_kw=14.0,
        site_export_limit_kw=14.0,
        inverter_limit_kw=None,
        degradation_cost_pln_per_kwh=0.05,
    )
    values.update(overrides)
    return ModeOptimiserParams(**values)  # type: ignore[arg-type]


def test_replay_scores_avoided_cost_against_same_native_series() -> None:
    intervals = [
        ReplayInterval(1.0, 0.0, 0.0, 0.1, 0.0),
        ReplayInterval(1.0, 0.0, 0.0, 2.0, 2.0),
    ]
    result = evaluate_replay(
        intervals,
        [Decision(Mode.GRID_CHARGE, 4.0), Decision(Mode.EXPORT, 4.0)],
        soc_start_kwh=2.0,
        params=params(),
    )
    assert result.avoided_cost_pln > 0
    assert result.battery_throughput_kwh == 8.0


def test_replay_terminal_value_penalizes_horizon_edge_dumping() -> None:
    result = evaluate_replay(
        [ReplayInterval(1.0, 0.0, 0.0, 1.0, 0.1)],
        [Decision(Mode.EXPORT, 4.0)],
        soc_start_kwh=6.0,
        params=params(terminal_soc_salvage_auto=True),
    )
    assert result.avoided_cost_pln < 0


def test_replay_does_not_clip_house_import_to_inverter_limit() -> None:
    result = evaluate_replay(
        [ReplayInterval(1.0, 0.0, 12.0, 1.0, 0.0)],
        [Decision(Mode.LOCAL_MSC)], soc_start_kwh=2.0,
        params=params(inverter_limit_kw=6.6, site_export_limit_kw=6.6),
    )
    assert result.realized_cost_pln == 12.0
    assert result.native_cost_pln == 12.0


def test_replay_rejects_unserved_load() -> None:
    with pytest.raises(ValueError, match="unserved demand"):
        evaluate_replay(
            [ReplayInterval(1.0, 0.0, 15.0, 1.0, 0.0)],
            [Decision(Mode.LOCAL_MSC)], soc_start_kwh=2.0,
            params=params(inverter_limit_kw=6.6),
        )


def test_zero_export_command_falls_back_to_native_even_with_pv_clipping() -> None:
    result = evaluate_replay(
        [ReplayInterval(1.0, 10.0, 1.0, 1.0, -1.0)],
        [Decision(Mode.EXPORT)], soc_start_kwh=5.0,
        params=params(inverter_limit_kw=6.6, site_export_limit_kw=6.6),
    )
    assert result.realized_cost_pln == result.native_cost_pln
    assert result.ending_soc_kwh == 9.8
    assert result.battery_throughput_kwh == 4.8


def test_replay_and_milp_agree_with_shared_inverter() -> None:
    p = params(
        charge_strategy="pv_first", pv_first_verified=True, pv_first_night_verified=True,
        inverter_limit_kw=6.6, site_export_limit_kw=6.6,
        max_charge_kw=8.8, max_discharge_kw=9.6,
    )
    inputs = [
        ModeIntervalInput("2026-08-01T00:00:00+00:00", 0.25, 0.5, 2.5, -10.0, 0.0),
        ModeIntervalInput("2026-08-01T00:15:00+00:00", 0.25, 0.75, 0.5, 10.0, 10.0),
        ModeIntervalInput("2026-08-01T00:30:00+00:00", 0.25, 5.0, 0.25, 1.0, -1.0),
        ModeIntervalInput("2026-08-01T00:45:00+00:00", 0.25, 0.0, 3.0, 1.0, 0.0),
    ]
    plan = optimise_modes(inputs, 5.0, p)
    assert plan.status == "optimal"
    assert {step.mode for step in plan.steps} == {Mode.LOCAL_MSC, Mode.GRID_CHARGE, Mode.EXPORT}
    replay = evaluate_replay(
        [ReplayInterval(i.dt_hours, i.pv_energy_kwh, i.load_energy_kwh,
                        i.buy_price, i.sell_price) for i in inputs],
        plan.steps, soc_start_kwh=5.0, params=p,
    )
    assert replay.realized_cost_pln == pytest.approx(plan.objective_pln, abs=1e-5)
    assert replay.ending_soc_kwh == pytest.approx(plan.steps[-1].soc_kwh_end, abs=1e-6)


def test_unserved_grid_charge_falls_back_before_rejecting_load() -> None:
    result = evaluate_replay(
        [ReplayInterval(1.0, 0.0, 15.0, 1.0, 0.0)],
        [Decision(Mode.GRID_CHARGE, 4.0)], soc_start_kwh=8.0,
        params=params(inverter_limit_kw=6.6),
    )
    assert result.realized_cost_pln == result.native_cost_pln
    assert result.battery_throughput_kwh == 5.0
    assert result.ending_soc_kwh == 3.0


def test_unserved_grid_charge_still_rejects_when_native_cannot_serve() -> None:
    with pytest.raises(ValueError, match="unserved demand"):
        evaluate_replay(
            [ReplayInterval(1.0, 0.0, 15.0, 1.0, 0.0)],
            [Decision(Mode.GRID_CHARGE, 4.0)], soc_start_kwh=2.0,
            params=params(inverter_limit_kw=6.6),
        )


@pytest.mark.parametrize("mode,load,pv,soc,cap,expected_charge,expected_discharge", [
    (Mode.GRID_CHARGE, 12.0, 0.0, 5.0, 6.6, 2.0 * math.sqrt(0.9), 0.0),
    (Mode.EXPORT, 2.0, 5.0, 8.0, 6.6, 0.0, 1.6 / math.sqrt(0.9)),
])
def test_replay_retains_actionable_headroom_clamped_command(
    mode, load, pv, soc, cap, expected_charge, expected_discharge,
) -> None:
    p = params(inverter_limit_kw=cap, site_export_limit_kw=6.6)
    result = evaluate_replay(
        [ReplayInterval(1.0, pv, load, 1.0, 1.0)],
        [Decision(mode, 4.0)], soc_start_kwh=soc, params=p,
    )
    assert result.ending_soc_kwh == pytest.approx(
        soc + expected_charge - expected_discharge, abs=1e-6,
    )
    assert result.battery_throughput_kwh == pytest.approx(
        expected_charge + expected_discharge, abs=1e-6,
    )
    exchange = load - pv + expected_charge / p.eta_charge
    exchange -= expected_discharge * p.eta_discharge
    assert result.realized_cost_pln == pytest.approx(
        exchange + (expected_charge + expected_discharge)*p.degradation_cost_pln_per_kwh,
        abs=1e-6,
    )


@pytest.mark.parametrize("mode,load,pv,inverter", [
    (Mode.GRID_CHARGE, 13.95, 0.0, 6.6),  # Battery power below deadband.
    (Mode.GRID_CHARGE, 0.0, 0.0, 0.3),  # Import below meter-effect threshold.
    (Mode.EXPORT, 0.0, 6.55, 6.6),  # Battery power below deadband despite PV export.
    (Mode.EXPORT, 6.3, 0.0, 6.6),  # Export below meter-effect threshold.
])
def test_replay_falls_back_when_bounded_command_is_not_actionable(mode, load, pv, inverter):
    result = evaluate_replay(
        [ReplayInterval(1.0, pv, load, 1.0, 1.0)],
        [Decision(mode, 9.0)], soc_start_kwh=8.0,
        params=params(inverter_limit_kw=inverter, max_discharge_kw=9.6),
    )
    assert result.realized_cost_pln == result.native_cost_pln
