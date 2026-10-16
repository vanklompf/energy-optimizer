from __future__ import annotations

import datetime as dt
import json

import pytest

from energy_optimizer.ev import EvRequirements
from energy_optimizer.mode_optimiser import Mode, ModeOptimiseResult, ModeStepResult
from energy_optimizer.service import Service
from energy_optimizer.store import EvTelemetry, Price, Run, Telemetry


@pytest.mark.parametrize(
    "first_status,retry_status,minimum,target,attempts,blocked",
    [
        ("infeasible", "optimal", 1, 3, 1, True),
        ("infeasible", "infeasible", 1, 3, 1, True),
        ("infeasible", "optimal", 1, 1, 1, True),
        ("feasible_timeout", "optimal", 1, 3, 1, True),
        ("error", "optimal", 1, 3, 1, True),
        ("optimal", "optimal", 1, 3, 1, False),
    ],
)
async def test_joint_plan_failure_is_not_retried_as_a_different_ev_commitment(
    settings, store, monkeypatch,
    first_status, retry_status, minimum, target, attempts, blocked,
):
    now = dt.datetime(2026, 9, 6, 12, tzinfo=dt.UTC)
    settings.ev_control_enabled = True
    service = Service(settings, store)
    with store.session() as session:
        session.add(Telemetry(ts=now, soc_pct=100, stale=False))
        session.add(EvTelemetry(ts=now, soc_pct=40, charging_status="2", switch_on=False,
                                stale=False, fault=False))
        session.add(Price(interval_start=now, buy_gross=1, sell_gross=0.1, source="api"))

    async def forecast(*args):
        return {now: 1.0}, {now: 0.1}, "ok", "ok", 1.0, {}, {}

    seen = []

    async def solve(intervals, soc, params):
        seen.append(params)
        status = first_status if len(seen) == 1 else retry_status
        return ModeOptimiseResult(
            status=status, objective_pln=0 if status == "optimal" else None,
            solve_ms=10, termination_status=status,
            steps=[ModeStepResult(
                interval_start=now.isoformat(), dt_hours=0.25, mode=Mode.LOCAL_MSC,
                commanded_battery_kwh=0, battery_charge_kwh=0, battery_discharge_kwh=0,
                grid_import_kwh=0, grid_export_kwh=0, soc_kwh_end=soc, soc_pct_end=100,
                expected_cost_pln=0,
            )] if status == "optimal" else [],
        )

    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    monkeypatch.setattr("energy_optimizer.service.build_ev_requirements",
                        lambda *args, **kwargs: EvRequirements(now, minimum, target))
    monkeypatch.setattr("energy_optimizer.service.optimise_modes_bounded", solve)
    run_id = await service.run_optimise()
    assert len(seen) == attempts
    assert seen[0].ev_target_slots == target
    assert seen[0].ev_joint
    with store.session() as session:
        run = session.get(Run, run_id)
        assert (run.status == "blocked") is blocked
        assert run.solve_ms == attempts * 10
        warnings = json.loads(run.safety)["warnings"]
        assert any("Optional EV charging removed" in warning for warning in warnings) == (
            attempts == 2
        )
