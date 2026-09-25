"""PuLP 4 stop reasons must never be mistaken for an actionable optimum."""

import pulp
import pytest

from energy_optimizer.mode_optimiser import optimise_modes, optimise_modes_bounded
from test_mode_optimiser import interval, params


@pytest.mark.parametrize("status", [
    s for s in pulp.LpSolveStatus if s != pulp.LpSolveStatus.Optimal
])
def test_non_optimal_incumbent_never_becomes_actionable(monkeypatch, status):
    monkeypatch.setattr(pulp.LpProblem, "solve", lambda *args, **kwargs: pulp.LpSolveStats(
        status=status, has_solution=True,
    ))
    result = optimise_modes([interval(0)], 2, params())
    assert result.status != "optimal"
    assert result.steps == []
    assert result.objective_pln is None


def test_optimal_status_without_a_solution_is_rejected(monkeypatch):
    monkeypatch.setattr(pulp.LpProblem, "solve", lambda *args, **kwargs: pulp.LpSolveStats(
        status=pulp.LpSolveStatus.Optimal, has_solution=False,
    ))
    result = optimise_modes([interval(0)], 2, params())
    assert result.status == "error"
    assert result.steps == []


async def test_cbc_fallback_reaches_optimal_without_gap_termination(monkeypatch):
    monkeypatch.setattr(pulp.HiGHS, "available", lambda self: False)
    result = await optimise_modes_bounded(
        [interval(0, pv_energy_kwh=1, sell_price=0)], 9.8,
        params(eta_charge=1, eta_discharge=1),
    )
    assert result.solver == "COIN_CMD"
    assert result.status == "optimal"
    assert result.steps[0].grid_export_kwh == pytest.approx(1)
