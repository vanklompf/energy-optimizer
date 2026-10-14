"""Compact fixed-power EV choices and conditional native battery dispatch."""

from __future__ import annotations

from typing import Any

import pulp


def candidate_indices(intervals: Any, params: Any, count: int) -> set[int]:
    """Bound joint EV decisions to early, low-cost and solar opportunities.

    The shortlist is explicit model scope, not a claim of full-horizon scheduling
    optimality. Keep enough slots in each ranking to fill the car, plus the cheapest
    pre-readiness alternatives. Rebuild from measured SoC at every replan.
    """
    eligible = [i for i, slot in enumerate(intervals) if slot.ev_available]
    if len(eligible) <= 24:
        return set(eligible)
    count = max(1, count)
    def cost(i: int) -> tuple[float, int]:
        slot = intervals[i]
        energy = params.ev_charge_power_kw * slot.dt_hours
        solar = min(energy, max(0.0, slot.pv_energy_kwh - slot.load_energy_kwh))
        return (((energy - solar) * slot.buy_price + solar * slot.sell_price) / energy, i)
    early = eligible[:count]
    cheap = sorted(eligible, key=cost)[:count]
    solar = sorted(
        eligible, key=lambda i: (intervals[i].load_energy_kwh - intervals[i].pv_energy_kwh, i)
    )[:count]
    before = sorted([i for i in eligible if intervals[i].ev_required_soon], key=cost)[:count]
    mandatory = [i for i in eligible if intervals[i].ev_must_charge]
    return set(early + cheap + solar + before + mandatory)


def native_case(
    problem: pulp.LpProblem, *, name: str, selected: Any, load: float, pv: float,
    output: Any, clipped: Any, local_mode: Any, grid_charge_mode: Any,
    local_charge: Any, local_discharge: Any, export_discharge: Any,
    grid_import: Any, grid_export: Any, available: Any, previous: Any,
    params: Any, dt_h: float, soc_start: float, big_m: float,
    limiter: Any, clipping: Any,
) -> tuple[float, float]:
    """Enforce the existing native transition for one discrete EV load case.

    Off/full/final-partial are constant loads, retaining tight native min constraints
    instead of allowing a continuous EV load to manipulate local dispatch.
    Return each case's charge/discharge caps for an aggregate relaxation bound.
    """
    absent = 1 - selected
    inactive = 1 - local_mode + absent
    cap = load + params.site_export_limit_kw * dt_h
    if params.inverter_limit_kw is not None:
        cap = min(cap, params.inverter_limit_kw * dt_h)
    problem += output <= cap + params.ev_charge_power_kw * dt_h * absent
    problem += (
        local_discharge + export_discharge
        <= max(0.0, cap - pv) / params.eta_discharge
        + params.ev_charge_power_kw * dt_h / params.eta_discharge * absent
    )
    if pv > cap:
        problem += clipped <= pv * (clipping + absent)
        problem += output >= cap - big_m * (1 - clipping + absent)
    else:
        problem += clipped <= pv * absent
    if params.charge_strategy != "pv_first" and pv > load + 1e-9:
        problem += grid_charge_mode <= absent

    upper = min(params.battery_capacity_kwh, params.soc_max_kwh)
    floor = min(soc_start, params.soc_min_kwh)
    net = min(load, cap) - pv
    if net >= 0:
        discharge = min(net / params.eta_discharge, params.max_discharge_kw * dt_h,
                        max(0.0, cap - pv) / params.eta_discharge)
        problem += local_charge <= params.max_charge_kw * dt_h * absent
        problem += grid_export <= params.site_export_limit_kw * dt_h * inactive
        problem += local_discharge <= discharge + params.max_discharge_kw * dt_h * absent
        problem += local_discharge >= discharge * (limiter - inactive)
        problem += (
            local_discharge >= available
            - max(0.0, max(upper, soc_start) - params.soc_min_kwh) * (limiter + inactive)
        )
        return 0.0, discharge
    else:
        charge = min(-net * params.eta_charge, params.max_charge_kw * dt_h)
        problem += local_discharge <= params.max_discharge_kw * dt_h * absent
        if load <= cap:
            problem += grid_import <= params.site_import_limit_kw * dt_h * inactive
        else:
            problem += grid_export <= params.site_export_limit_kw * dt_h * inactive
        problem += local_charge <= charge + params.max_charge_kw * dt_h * absent
        problem += local_charge >= charge * (limiter - inactive)
        problem += local_charge >= upper - previous - (upper - floor) * (limiter + inactive)
        return charge, 0.0
