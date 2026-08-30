from __future__ import annotations

import math

from energy_optimizer.mode_optimiser import Mode, ModeOptimiserParams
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
