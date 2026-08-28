"""Duration-aware explicit-flow MILP optimiser (HiGHS via PuLP).

Rolling-horizon plan over aligned steps. Each interval carries ``dt_hours`` and all
equations operate on interval *energies* (kWh), never mixed kW/kWh. Explicit source/dest
flows make the battery-export and grid-charge feature flags exact. Two binaries per
interval (``is_charging``, ``is_importing``) forbid simultaneous charge/discharge and
simultaneous import/export, which is essential once prices can be negative.

All battery flow variables (``pv_to_battery``, ``grid_to_battery``, ``battery_to_load``,
``battery_to_grid``) are measured on the SoC side, exactly as in the design's dynamics
equation. Conversion losses appear where energy crosses the battery/grid boundary.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace

import pulp

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class IntervalInput:
    """One optimisation interval. Prices in PLN/kWh; energies in kWh."""

    interval_start: str  # ISO timestamp (opaque to the solver)
    dt_hours: float
    pv_energy_kwh: float
    load_energy_kwh: float
    buy_price: float  # full import price incl. distribution etc.
    sell_price: float
    price_is_real: bool = True  # False for padded/forecast prices
    ev_available: bool = False
    ev_required_soon: bool = False
    ev_opportunistic_allowed: bool = True


@dataclass(slots=True)
class OptimiserParams:
    battery_capacity_kwh: float
    soc_min_kwh: float
    battery_hard_min_kwh: float
    soc_max_kwh: float
    max_charge_kw: float
    max_discharge_kw: float
    eta_charge: float
    eta_discharge: float
    site_import_limit_kw: float
    site_export_limit_kw: float
    inverter_limit_kw: float | None
    degradation_cost_pln_per_kwh: float
    import_price_adjustment_pln_kwh: float = 0.0
    allow_battery_export: bool = True
    allow_grid_charging: bool = True
    # Extra costs that suppress tiny/uncertain arbitrage cycling.
    activation_margin_pln_kwh: float = 0.0
    grid_charge_margin_pln_kwh: float = 0.0
    minimum_export_spread_pln_kwh: float = 0.0
    minimum_action_power_kw: float = 0.12
    terminal_soc_salvage_pln_kwh: float = 0.0
    terminal_soc_salvage_auto: bool = False
    preserve_terminal_soc: bool = False
    ev_charge_power_kw: float = 0.0
    ev_target_slots: int = 0
    ev_minimum_slots: int = 0
    ev_early_start_value_pln_per_hour: float = 10.0
    ev_opportunistic_terminal_soc_kwh: float = 0.0


@dataclass(slots=True)
class PlanStepResult:
    interval_start: str
    dt_hours: float
    pv_to_load_kwh: float
    pv_to_ev_kwh: float
    pv_to_battery_kwh: float
    pv_to_grid_kwh: float
    grid_to_load_kwh: float
    grid_to_ev_kwh: float
    grid_to_battery_kwh: float
    battery_to_load_kwh: float
    battery_to_grid_kwh: float
    battery_to_ev_kwh: float
    curtail_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    soc_kwh_end: float
    soc_pct_end: float
    ev_charge_kwh: float = 0.0
    ev_minimum_charge_kwh: float = 0.0
    ev_opportunistic_charge_kwh: float = 0.0
    marginal_value: float | None = None
    reason_codes: tuple[str, ...] = ()


@dataclass(slots=True)
class OptimiseResult:
    status: str  # "optimal" | "infeasible" | "error"
    objective_pln: float | None
    steps: list[PlanStepResult] = field(default_factory=list)
    solve_ms: float = 0.0
    solver: str = "unknown"


def terminal_salvage_price(
    params: OptimiserParams, intervals: list[IntervalInput]
) -> float:
    """Value of a kWh still stored when the horizon ends, in PLN/kWh.

    Zero makes the solver treat leftover energy as worthless, and since the horizon
    ends at Pstryk's publication edge — sometimes only ~10 h out — that biases every
    plan toward emptying the battery into that edge. Derive it instead from the
    cheapest import the horizon can actually see: stored energy is worth at least what
    buying it back would cost, after discharge losses and the cycle's degradation. The
    cheapest visible price keeps this a floor rather than speculation, so it removes
    the dump bias without inventing arbitrage the prices do not support.
    """
    if params.terminal_soc_salvage_pln_kwh:
        return params.terminal_soc_salvage_pln_kwh
    if not params.terminal_soc_salvage_auto:
        return 0.0
    buys = [
        itv.buy_price + params.import_price_adjustment_pln_kwh
        for itv in intervals
        if itv.price_is_real
    ]
    if not buys:
        return 0.0
    return max(
        0.0, min(buys) * params.eta_discharge - params.degradation_cost_pln_per_kwh
    )


def optimise(
    intervals: list[IntervalInput],
    soc_start_kwh: float,
    params: OptimiserParams,
    *,
    solver: pulp.LpSolver | None = None,
    msg: bool = False,
) -> OptimiseResult:
    """Solve the rolling-horizon MILP. Returns a plan and metadata."""
    if not intervals:
        return OptimiseResult(status="error", objective_pln=None, solver="none")

    t0 = time.perf_counter()
    n = len(intervals)
    prob = pulp.LpProblem("energy_optimizer", pulp.LpMinimize)

    def var(name: str, i: int, up: float | None = None) -> pulp.LpVariable:
        return pulp.LpVariable(f"{name}_{i}", lowBound=0, upBound=up)

    pv_to_load, pv_to_batt, pv_to_grid, pv_to_ev, curtail = [], [], [], [], []
    grid_to_load, grid_to_batt, grid_to_ev = [], [], []
    batt_to_load, batt_to_grid = [], []
    batt_to_ev_minimum, batt_to_ev_opportunistic = [], []
    grid_import, grid_export = [], []
    soc = []  # soc[i] = SoC at END of interval i
    is_charging, is_importing = [], []
    is_grid_charge, is_export = [], []
    is_ev_minimum, is_ev_opportunistic = [], []

    for i, itv in enumerate(intervals):
        pv_to_load.append(var("pv_to_load", i))
        pv_to_batt.append(var("pv_to_batt", i))
        pv_to_grid.append(var("pv_to_grid", i))
        pv_to_ev.append(var("pv_to_ev", i))
        curtail.append(var("curtail", i))
        grid_to_load.append(var("grid_to_load", i))
        grid_to_ev.append(var("grid_to_ev", i))
        has_real_future_price = any(intervals[j].price_is_real for j in range(i + 1, n))
        ev_energy = params.ev_charge_power_kw * itv.dt_hours
        allow_grid_charge_i = (
            params.allow_grid_charging
            and itv.price_is_real
            and has_real_future_price
            and itv.pv_energy_kwh <= itv.load_energy_kwh + ev_energy + 1e-9
        )
        allow_export_i = params.allow_battery_export and itv.price_is_real
        grid_to_batt.append(var("grid_to_batt", i) if allow_grid_charge_i else _zero(i, "g2b"))
        batt_to_load.append(var("batt_to_load", i))
        batt_to_grid.append(var("batt_to_grid", i) if allow_export_i else _zero(i, "b2g"))
        batt_to_ev_minimum.append(var("batt_to_ev_minimum", i))
        batt_to_ev_opportunistic.append(var("batt_to_ev_opportunistic", i))
        grid_import.append(var("grid_import", i))
        grid_export.append(var("grid_export", i))
        soc.append(
            pulp.LpVariable(
                f"soc_{i}",
                lowBound=params.battery_hard_min_kwh,
                upBound=params.battery_capacity_kwh,
            )
        )
        is_charging.append(pulp.LpVariable(f"is_charging_{i}", cat="Binary"))
        is_importing.append(pulp.LpVariable(f"is_importing_{i}", cat="Binary"))
        is_grid_charge.append(
            pulp.LpVariable(f"is_grid_charge_{i}", cat="Binary")
            if allow_grid_charge_i
            else _zero(i, "grid_charge_mode")
        )
        is_export.append(
            pulp.LpVariable(f"is_export_{i}", cat="Binary")
            if allow_export_i
            else _zero(i, "export_mode")
        )
        is_ev_minimum.append(
            pulp.LpVariable(f"is_ev_charging_{i}", cat="Binary")
            if (
                itv.ev_available
                and itv.ev_required_soon
                and params.ev_charge_power_kw > 0
                and params.ev_minimum_slots > 0
            )
            else _zero(i, "ev")
        )
        is_ev_opportunistic.append(
            pulp.LpVariable(f"is_ev_opportunistic_{i}", cat="Binary")
            if (
                itv.ev_available
                and itv.ev_opportunistic_allowed
                and params.ev_charge_power_kw > 0
                and params.ev_target_slots > params.ev_minimum_slots
            )
            else _zero(i, "ev_opp")
        )

    # Objective: import cost - export revenue + degradation + activation margins.
    obj_terms = []
    for i, itv in enumerate(intervals):
        buy = itv.buy_price + params.import_price_adjustment_pln_kwh
        obj_terms.append(grid_import[i] * buy)
        obj_terms.append(-grid_export[i] * itv.sell_price)
        batt_to_ev = batt_to_ev_minimum[i] + batt_to_ev_opportunistic[i]
        throughput = (
            pv_to_batt[i] + grid_to_batt[i] + batt_to_load[i] + batt_to_grid[i] + batt_to_ev
        )
        obj_terms.append(throughput * params.degradation_cost_pln_per_kwh)
        # Activation / spread margins apply to deliberate arbitrage cycling only.
        obj_terms.append(
            (grid_to_batt[i] + batt_to_grid[i]) * params.activation_margin_pln_kwh
        )
        obj_terms.append(grid_to_batt[i] * params.grid_charge_margin_pln_kwh)
        obj_terms.append(batt_to_grid[i] * params.minimum_export_spread_pln_kwh)
        # User preference: once forecast-backed, opportunistic EV energy is front-loaded.
        obj_terms.append(
            is_ev_opportunistic[i] * i * itv.dt_hours * params.ev_early_start_value_pln_per_hour
        )
    salvage = terminal_salvage_price(params, intervals)
    if salvage and not params.preserve_terminal_soc:
        obj_terms.append(-soc[n - 1] * salvage)
    prob += pulp.lpSum(obj_terms)

    for i, itv in enumerate(intervals):
        dt_h = itv.dt_hours
        ev_on = is_ev_minimum[i] + is_ev_opportunistic[i]
        ev_energy = params.ev_charge_power_kw * dt_h
        pv_direct_without_ev = min(itv.pv_energy_kwh, itv.load_energy_kwh)
        pv_direct_with_ev = min(itv.pv_energy_kwh, itv.load_energy_kwh + ev_energy)
        pv_direct = pv_direct_without_ev + (
            pv_direct_with_ev - pv_direct_without_ev
        ) * ev_on
        surplus_without_ev = max(0.0, itv.pv_energy_kwh - itv.load_energy_kwh)
        surplus_with_ev = max(0.0, itv.pv_energy_kwh - itv.load_energy_kwh - ev_energy)
        pv_surplus = surplus_without_ev + (surplus_with_ev - surplus_without_ev) * ev_on
        deficit_without_ev = max(0.0, itv.load_energy_kwh - itv.pv_energy_kwh)
        deficit_with_ev = max(0.0, itv.load_energy_kwh + ev_energy - itv.pv_energy_kwh)
        load_deficit = deficit_without_ev + (deficit_with_ev - deficit_without_ev) * ev_on
        local_mode = 1 - is_grid_charge[i] - is_export[i]
        big_m = max(
            params.battery_capacity_kwh,
            params.max_charge_kw * dt_h,
            params.max_discharge_kw * dt_h,
            itv.pv_energy_kwh + itv.load_energy_kwh + ev_energy,
            1.0,
        )

        prob += is_grid_charge[i] + is_export[i] <= 1, f"exception_mode_{i}"
        prob += grid_to_batt[i] <= big_m * is_grid_charge[i], f"grid_charge_mode_{i}"
        prob += batt_to_grid[i] <= big_m * is_export[i], f"battery_export_mode_{i}"
        prob += (
            grid_to_batt[i] >= params.minimum_action_power_kw * dt_h * is_grid_charge[i],
            f"grid_charge_active_{i}",
        )
        prob += (
            batt_to_grid[i] >= params.minimum_action_power_kw * dt_h * is_export[i],
            f"battery_export_active_{i}",
        )
        prob += (
            soc[i] <= params.soc_max_kwh + big_m * (1 - is_grid_charge[i]),
            f"grid_charge_ceiling_{i}",
        )
        if itv.pv_energy_kwh > itv.load_energy_kwh + ev_energy + 1e-9:
            prob += is_grid_charge[i] == 0, f"grid_charge_no_pv_surplus_{i}"
        elif itv.pv_energy_kwh > itv.load_energy_kwh + 1e-9:
            prob += is_grid_charge[i] <= ev_on, f"grid_charge_requires_ev_load_{i}"

        # Native MSC gives forecast PV first claim on aggregate house + EV load.
        prob += pv_to_load[i] + pv_to_ev[i] == pv_direct, f"pv_direct_priority_{i}"

        prev = soc_start_kwh if i == 0 else soc[i - 1]
        charge_limits = (
            pv_surplus * params.eta_charge,
            params.max_charge_kw * dt_h,
            params.battery_capacity_kwh - prev,
        )
        charge_limiters = [
            pulp.LpVariable(f"msc_charge_limiter_{i}_{j}", cat="Binary")
            for j in range(3)
        ]
        prob += pulp.lpSum(charge_limiters) == local_mode, f"msc_charge_limiter_one_{i}"
        prob += pv_to_batt[i] <= big_m * local_mode, f"msc_charge_local_{i}"
        for j, limit in enumerate(charge_limits):
            prob += pv_to_batt[i] <= limit + big_m * (1 - local_mode), f"msc_charge_ub_{i}_{j}"
            prob += (
                pv_to_batt[i] >= limit - big_m * (1 - charge_limiters[j]),
                f"msc_charge_lb_{i}_{j}",
            )

        local_discharge = (
            batt_to_load[i] + batt_to_ev_minimum[i] + batt_to_ev_opportunistic[i]
        )
        reserve_floor = min(soc_start_kwh, params.soc_min_kwh)
        if i == 0:
            reserve_available = max(0.0, soc_start_kwh - params.soc_min_kwh)
        else:
            reserve_available = var("reserve_available", i)
            is_above_reserve = pulp.LpVariable(f"is_above_reserve_{i}", cat="Binary")
            reserve_gap = prev - params.soc_min_kwh
            prob += reserve_available >= reserve_gap, f"reserve_available_lb_{i}"
            prob += (
                reserve_available <= reserve_gap + big_m * (1 - is_above_reserve),
                f"reserve_available_exact_{i}",
            )
            prob += (
                reserve_available <= big_m * is_above_reserve,
                f"reserve_available_zero_{i}",
            )
            prob += reserve_gap <= big_m * is_above_reserve, f"reserve_side_ub_{i}"
            prob += reserve_gap >= -big_m * (1 - is_above_reserve), f"reserve_side_lb_{i}"
        discharge_limits = (
            load_deficit / params.eta_discharge,
            params.max_discharge_kw * dt_h,
            reserve_available,
        )
        discharge_limiters = [
            pulp.LpVariable(f"msc_discharge_limiter_{i}_{j}", cat="Binary")
            for j in range(3)
        ]
        prob += (
            pulp.lpSum(discharge_limiters) == local_mode,
            f"msc_discharge_limiter_one_{i}",
        )
        # A deliberate export command must also carry the residual site load; the
        # inverter limit is total battery discharge, not net meter export.
        prob += (
            local_discharge <= big_m * (local_mode + is_export[i]),
            f"load_discharge_active_{i}",
        )
        prob += (
            local_discharge >= load_deficit / params.eta_discharge - big_m * (1 - is_export[i]),
            f"export_serves_load_lb_{i}",
        )
        prob += (
            local_discharge <= load_deficit / params.eta_discharge + big_m * (1 - is_export[i]),
            f"export_serves_load_ub_{i}",
        )
        for j, limit in enumerate(discharge_limits):
            prob += (
                local_discharge <= limit + big_m * (1 - local_mode),
                f"msc_discharge_ub_{i}_{j}",
            )
            prob += (
                local_discharge >= limit - big_m * (1 - discharge_limiters[j]),
                f"msc_discharge_lb_{i}_{j}",
            )
        prob += (
            batt_to_load[i]
            + batt_to_grid[i]
            + batt_to_ev_minimum[i]
            + batt_to_ev_opportunistic[i]
            <= reserve_available,
            f"all_discharge_above_reserve_{i}",
        )
        # PV allocation (charge measured on SoC side => divide by eta_c to get PV consumed).
        prob += (
            (
                pv_to_load[i]
                + pv_to_batt[i] / params.eta_charge
                + pv_to_grid[i]
                + pv_to_ev[i]
                + curtail[i]
                == itv.pv_energy_kwh
            ),
            f"pv_alloc_{i}",
        )
        # Load supply (battery delivers battery_to_load * eta_d to the load).
        prob += (
            (
                pv_to_load[i] + grid_to_load[i] + batt_to_load[i] * params.eta_discharge
                == itv.load_energy_kwh
            ),
            f"house_load_supply_{i}",
        )
        prob += (
            (
                pv_to_ev[i]
                + grid_to_ev[i]
                + (batt_to_ev_minimum[i] + batt_to_ev_opportunistic[i]) * params.eta_discharge
                == (is_ev_minimum[i] + is_ev_opportunistic[i])
                * params.ev_charge_power_kw
                * itv.dt_hours
            ),
            f"ev_supply_{i}",
        )
        prob += is_ev_minimum[i] + is_ev_opportunistic[i] <= 1, f"ev_mode_{i}"
        prob += (
            batt_to_ev_minimum[i] <= params.max_discharge_kw * dt_h * is_ev_minimum[i],
            f"battery_to_ev_minimum_mode_{i}",
        )
        prob += (
            batt_to_ev_opportunistic[i] <= params.max_discharge_kw * dt_h * is_ev_opportunistic[i],
            f"battery_to_ev_opportunistic_mode_{i}",
        )
        # Guaranteed pre-departure energy may use grid. During a normal opportunistic
        # slot the complete site import must be zero: PV plus stationary battery above
        # reserve must cover both the house and EV.
        prob += (
            (
                grid_import[i]
                <= params.site_import_limit_kw * itv.dt_hours * (1 - is_ev_opportunistic[i])
            ),
            f"ev_no_grid_import_{i}",
        )
        # Grid import/export composition.
        prob += (
            (
                grid_import[i]
                == grid_to_load[i] + grid_to_ev[i] + grid_to_batt[i] / params.eta_charge
            ),
            f"grid_import_{i}",
        )
        prob += (
            (grid_export[i] == pv_to_grid[i] + batt_to_grid[i] * params.eta_discharge),
            f"grid_export_{i}",
        )
        # Battery dynamics.
        prob += (
            (
                soc[i]
                == prev
                + pv_to_batt[i]
                + grid_to_batt[i]
                - batt_to_load[i]
                - batt_to_grid[i]
                - batt_to_ev_minimum[i]
                - batt_to_ev_opportunistic[i]
            ),
            f"soc_dyn_{i}",
        )
        # Neither guaranteed nor opportunistic EV demand may consume stationary
        # battery energy below the operating reserve.
        prob += soc[i] >= reserve_floor, f"reserve_floor_{i}"
        # Charge / discharge power limits (SoC side) gated by is_charging.
        prob += (
            (pv_to_batt[i] + grid_to_batt[i] <= params.max_charge_kw * dt_h * is_charging[i]),
            f"charge_lim_{i}",
        )
        prob += (
            (
                batt_to_load[i]
                + batt_to_grid[i]
                + batt_to_ev_minimum[i]
                + batt_to_ev_opportunistic[i]
                <= params.max_discharge_kw * dt_h * (1 - is_charging[i])
            ),
            f"discharge_lim_{i}",
        )
        # Grid direction limits gated by is_importing.
        prob += (
            (grid_import[i] <= params.site_import_limit_kw * dt_h * is_importing[i]),
            f"import_lim_{i}",
        )
        prob += (
            (grid_export[i] <= params.site_export_limit_kw * dt_h * (1 - is_importing[i])),
            f"export_lim_{i}",
        )
        # Optional combined inverter throughput limit.
        if params.inverter_limit_kw is not None:
            cap = params.inverter_limit_kw * dt_h
            prob += grid_import[i] + grid_export[i] <= cap, f"inverter_lim_{i}"

    if params.preserve_terminal_soc:
        prob += soc[n - 1] >= soc_start_kwh, "terminal_preserve"

    prob += pulp.lpSum(is_ev_minimum) == params.ev_minimum_slots, "ev_minimum_slots"
    prob += (
        (
            pulp.lpSum(is_ev_opportunistic)
            == max(0, params.ev_target_slots - params.ev_minimum_slots)
        ),
        "ev_opportunistic_slots",
    )

    # Forecast-backed opportunistic charging is permitted only when the same plan
    # still fills the stationary battery to its configured target. Do not let the
    # solver satisfy that terminal condition by importing energy into the battery.
    if (
        params.ev_opportunistic_terminal_soc_kwh > 0
        and params.ev_target_slots > params.ev_minimum_slots
    ):
        prob += (
            soc[n - 1] >= params.ev_opportunistic_terminal_soc_kwh,
            "ev_battery_filled_later",
        )
        for i in range(n):
            prob += grid_to_batt[i] == 0, f"ev_no_grid_battery_recovery_{i}"

    chosen_solver = solver or _default_solver(msg=msg)
    try:
        prob.solve(chosen_solver)
    except pulp.PulpSolverError as exc:  # pragma: no cover - solver env issue
        logger.error("Solver error: %s", exc)
        return OptimiseResult(
            status="error", objective_pln=None, solve_ms=_ms(t0), solver=_solver_name(chosen_solver)
        )

    status = pulp.LpStatus[prob.status]
    solve_ms = _ms(t0)
    if status != "Optimal":
        return OptimiseResult(
            status="infeasible" if status == "Infeasible" else "error",
            objective_pln=None,
            solve_ms=solve_ms,
            solver=_solver_name(chosen_solver),
        )

    steps: list[PlanStepResult] = []
    for i, itv in enumerate(intervals):
        soc_end = _val(soc[i])
        step = PlanStepResult(
            interval_start=itv.interval_start,
            dt_hours=itv.dt_hours,
            pv_to_load_kwh=_val(pv_to_load[i]),
            pv_to_ev_kwh=_val(pv_to_ev[i]),
            pv_to_battery_kwh=_val(pv_to_batt[i]),
            pv_to_grid_kwh=_val(pv_to_grid[i]),
            grid_to_load_kwh=_val(grid_to_load[i]),
            grid_to_ev_kwh=_val(grid_to_ev[i]),
            grid_to_battery_kwh=_val(grid_to_batt[i]),
            battery_to_load_kwh=_val(batt_to_load[i]),
            battery_to_grid_kwh=_val(batt_to_grid[i]),
            battery_to_ev_kwh=(_val(batt_to_ev_minimum[i]) + _val(batt_to_ev_opportunistic[i])),
            curtail_kwh=_val(curtail[i]),
            grid_import_kwh=_val(grid_import[i]),
            grid_export_kwh=_val(grid_export[i]),
            soc_kwh_end=soc_end,
            soc_pct_end=100.0 * soc_end / params.battery_capacity_kwh
            if params.battery_capacity_kwh
            else 0.0,
            ev_charge_kwh=(_val(is_ev_minimum[i]) + _val(is_ev_opportunistic[i]))
            * params.ev_charge_power_kw
            * itv.dt_hours,
            ev_minimum_charge_kwh=_val(is_ev_minimum[i])
            * params.ev_charge_power_kw
            * itv.dt_hours,
            ev_opportunistic_charge_kwh=_val(is_ev_opportunistic[i])
            * params.ev_charge_power_kw
            * itv.dt_hours,
        )
        steps.append(
            replace(
                step,
                reason_codes=classify_step_reason_codes(step, soc_min_kwh=params.soc_min_kwh),
            )
        )

    return OptimiseResult(
        status="optimal",
        objective_pln=pulp.value(prob.objective),
        steps=steps,
        solve_ms=solve_ms,
        solver=_solver_name(chosen_solver),
    )


def classify_step_reason_codes(
    step: PlanStepResult, *, soc_min_kwh: float, eps: float = 1e-3
) -> tuple[str, ...]:
    """Stable machine-readable reason codes for a solved plan step."""
    codes: list[str] = []
    if step.ev_minimum_charge_kwh > eps:
        codes.append("ev_guaranteed")
    if step.ev_opportunistic_charge_kwh > eps:
        codes.append("ev_opportunistic")
    if step.grid_to_battery_kwh > eps:
        codes.append("grid_charge_arbitrage")
    if step.battery_to_grid_kwh > eps:
        codes.append("battery_export_arbitrage")
    self_use = (
        step.pv_to_load_kwh > eps
        or step.pv_to_battery_kwh > eps
        or step.battery_to_load_kwh > eps
        or step.battery_to_ev_kwh > eps
    )
    if (
        self_use
        and "grid_charge_arbitrage" not in codes
        and "battery_export_arbitrage" not in codes
    ):
        codes.append("self_consumption")
    idle = (
        step.pv_to_battery_kwh <= eps
        and step.grid_to_battery_kwh <= eps
        and step.battery_to_load_kwh <= eps
        and step.battery_to_grid_kwh <= eps
        and step.battery_to_ev_kwh <= eps
        and step.ev_charge_kwh <= eps
    )
    if idle and step.soc_kwh_end <= soc_min_kwh + eps:
        codes.append("reserve_hold")
    return tuple(codes)


def _default_solver(msg: bool = False) -> pulp.LpSolver:
    """Prefer HiGHS if available, otherwise fall back to CBC (bundled with PuLP)."""
    for factory in (
        lambda: pulp.HiGHS(msg=msg),  # highspy-based (preferred)
        lambda: pulp.HiGHS_CMD(msg=msg),  # external highs binary
    ):
        try:
            solver = factory()
            if solver.available():
                return solver
        except (AttributeError, pulp.PulpSolverError):
            continue
    return pulp.PULP_CBC_CMD(msg=msg)


def _solver_name(solver: pulp.LpSolver) -> str:
    return type(solver).__name__


def _zero(i: int, tag: str) -> pulp.LpVariable:
    """A variable pinned to zero, used to disable a flow via feature flag."""
    return pulp.LpVariable(f"{tag}_zero_{i}", lowBound=0, upBound=0)


def _val(v: pulp.LpVariable) -> float:
    x = v.value()
    return round(float(x), 6) if x is not None else 0.0


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 3)
