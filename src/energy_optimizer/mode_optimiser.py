"""Compact rolling-horizon optimiser for controllable battery modes.

Battery charge and discharge energies are measured on the SoC side. Grid exchange is
measured at the meter. Ordinary local dispatch is an approximation of Sigen Maximum Self
Consumption and is corrected from measured SoC on every planning cycle.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import math
import re
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path

import pulp

from .charge_strategy import solar_possible
from .ev import choose_ev_slot_indices
from .ev_optimisation import candidate_indices, native_case

logger = logging.getLogger(__name__)

SOLVER_TIME_LIMIT_SECONDS = 60


class Mode(StrEnum):
    LOCAL_MSC = "LOCAL_MSC"
    PV_EXPORT = "PV_EXPORT"
    GRID_CHARGE = "GRID_CHARGE"
    EXPORT = "EXPORT"


@dataclass(frozen=True, slots=True)
class ModeIntervalInput:
    interval_start: str
    dt_hours: float
    pv_energy_kwh: float
    load_energy_kwh: float
    buy_price: float
    sell_price: float
    price_is_real: bool = True
    ev_available: bool = False
    ev_required_soon: bool = False
    ev_opportunistic_allowed: bool = True
    ev_minimum: bool = False
    ev_opportunistic: bool = False
    ev_readiness_active: bool = False
    ev_must_charge: bool = False
    ev_top_up_progress: float = 0.0


@dataclass(frozen=True, slots=True)
class ModeOptimiserParams:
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
    # Isolated solver tests default these on. Service copies Settings direction
    # flags, which default off so a fresh dry_run plan is LOCAL_MSC-only.
    export_enabled: bool = True
    grid_charge_enabled: bool = True
    activation_margin_pln_kwh: float = 0.0
    # Charged once when a contiguous GRID_CHARGE or EXPORT session begins.
    fixed_activation_cost_pln: float = 0.0
    grid_charge_margin_pln_kwh: float = 0.0
    minimum_export_spread_pln_kwh: float = 0.0
    minimum_action_power_kw: float = 0.12
    minimum_meter_effect_power_kw: float = 0.50
    terminal_soc_salvage_pln_kwh: float = 0.0
    terminal_soc_salvage_auto: bool = False
    preserve_terminal_soc: bool = False
    ev_charge_power_kw: float = 0.0
    ev_target_slots: int = 0
    ev_minimum_slots: int = 0
    ev_early_start_value_pln_per_hour: float = 10.0
    ev_opportunistic_terminal_soc_kwh: float = 0.0
    ev_joint: bool = False
    ev_minimum_ac_kwh: float = 0.0
    ev_target_ac_kwh: float = 0.0
    ev_optional_value_pln_kwh: float = 1.0
    ev_cheap_price_pln_kwh: float = 0.60
    ev_force_charge: bool = False
    charge_strategy: str = "legacy_grid_first"
    pv_first_verified: bool = False
    pv_first_night_verified: bool = False
    pv_lat: float = 51.9194
    pv_lon: float = 19.1451


@dataclass(frozen=True, slots=True)
class NativeTransition:
    soc_kwh_end: float
    battery_charge_kwh: float
    battery_discharge_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    # Exceptional command rejected by site/inverter headroom, in AC kWh.
    spill_kwh: float = 0.0
    pv_clipped_kwh: float = 0.0


@dataclass(frozen=True, slots=True)
class ModeStepResult:
    interval_start: str
    dt_hours: float
    mode: Mode
    commanded_battery_kwh: float
    battery_charge_kwh: float
    battery_discharge_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    soc_kwh_end: float
    soc_pct_end: float
    expected_cost_pln: float
    ev_charge_kwh: float = 0.0
    ev_minimum_charge_kwh: float = 0.0
    ev_opportunistic_charge_kwh: float = 0.0
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ModeOptimiseResult:
    status: str
    objective_pln: float | None
    steps: list[ModeStepResult] = field(default_factory=list)
    solve_ms: float = 0.0
    solver: str = "unknown"
    termination_status: str | None = None
    solution_status: str | None = None
    solver_version: str | None = None
    configured_time_limit_seconds: float | None = None
    incumbent_objective_pln: float | None = None
    best_bound_pln: float | None = None
    gap: float | None = None
    ev_schedule_fixed_after_timeout: bool = False
    diagnostics: dict[str, object] = field(default_factory=dict)


def predict_transition(
    *,
    soc_start_kwh: float,
    net_demand_kwh: float,
    pv_energy_kwh: float,
    dt_hours: float,
    mode: Mode,
    commanded_battery_kwh: float,
    params: ModeOptimiserParams,
) -> NativeTransition:
    """Predict dispatch and physical PV clipping; reject unserved site demand."""
    if dt_hours <= 0:
        raise ValueError("dt_hours must be positive")
    soc = min(params.battery_capacity_kwh, max(params.battery_hard_min_kwh, soc_start_kwh))
    upper_soc = min(params.battery_capacity_kwh, params.soc_max_kwh)
    floor = min(soc, params.soc_min_kwh)
    charge = discharge = spill = 0.0
    load = net_demand_kwh + pv_energy_kwh
    suppressed_pv = 0.0
    if mode is Mode.GRID_CHARGE and params.charge_strategy == "legacy_grid_first":
        suppressed_pv = pv_energy_kwh
        pv_energy_kwh = 0.0
        net_demand_kwh = load
    import_cap = params.site_import_limit_kw * dt_hours
    output_cap = load + params.site_export_limit_kw * dt_hours
    inverter_cap = (
        params.inverter_limit_kw * dt_hours
        if params.inverter_limit_kw is not None else float("inf")
    )
    output_cap = min(output_cap, inverter_cap)
    discharge_headroom = max(0.0, output_cap - pv_energy_kwh) / params.eta_discharge

    if mode in {Mode.LOCAL_MSC, Mode.PV_EXPORT}:
        if mode is Mode.PV_EXPORT:
            # Native MSC with the charge ceiling frozen at entry SoC. A cloud/load
            # deficit still gets native battery support, never forced grid export.
            upper_soc = min(upper_soc, soc)
        # PV beyond the AC bridge can charge the DC battery even during site import.
        native_net = min(load, inverter_cap) - pv_energy_kwh
        if native_net < 0:
            surplus = -native_net
            charge = min(
                surplus * params.eta_charge,
                params.max_charge_kw * dt_hours,
                max(0.0, upper_soc - soc),
            )
            exchange = net_demand_kwh + charge / params.eta_charge
        else:
            discharge = min(
                net_demand_kwh / params.eta_discharge,
                params.max_discharge_kw * dt_hours,
                discharge_headroom,
                max(0.0, soc - floor),
            )
            exchange = net_demand_kwh - discharge * params.eta_discharge
    elif mode is Mode.GRID_CHARGE:
        charge = min(
            max(0.0, commanded_battery_kwh),
            params.max_charge_kw * dt_hours,
            max(0.0, upper_soc - soc),
        )
        bounded_charge = min(
            charge,
            max(0.0, min(import_cap - load, inverter_cap))
            * params.eta_charge,
        )
        if params.charge_strategy == "pv_first" and (
            not params.pv_first_verified
            or bounded_charge + 1e-6 < (
                pv_energy_kwh + params.minimum_meter_effect_power_kw * dt_hours
            ) * params.eta_charge
            or (pv_energy_kwh <= 0.01 * dt_hours and not params.pv_first_night_verified)
        ):
            return predict_transition(
                soc_start_kwh=soc_start_kwh, net_demand_kwh=net_demand_kwh,
                pv_energy_kwh=pv_energy_kwh, dt_hours=dt_hours, mode=Mode.LOCAL_MSC,
                commanded_battery_kwh=0.0, params=params,
            )
        spill = (charge - bounded_charge) / params.eta_charge
        charge = bounded_charge
        exchange = net_demand_kwh + charge / params.eta_charge
    else:
        discharge = min(
            max(0.0, commanded_battery_kwh),
            params.max_discharge_kw * dt_hours,
            max(0.0, soc - floor),
        )
        bounded_discharge = min(discharge, discharge_headroom)
        spill = (discharge - bounded_discharge) * params.eta_discharge
        discharge = bounded_discharge
        exchange = net_demand_kwh - discharge * params.eta_discharge

    pv_clipped = max(0.0, load - exchange - output_cap)
    exchange += pv_clipped
    if exchange > import_cap + 1e-6:
        raise ValueError("site import limit leaves unserved demand")
    return NativeTransition(
        soc_kwh_end=soc + charge - discharge,
        battery_charge_kwh=charge,
        battery_discharge_kwh=discharge,
        grid_import_kwh=max(0.0, exchange),
        grid_export_kwh=max(0.0, -exchange),
        spill_kwh=spill,
        pv_clipped_kwh=pv_clipped + suppressed_pv,
    )


def terminal_salvage_price(
    params: ModeOptimiserParams, intervals: list[ModeIntervalInput]
) -> float:
    """Value of terminal stored energy using the established cheapest-real-import rule."""
    if params.terminal_soc_salvage_pln_kwh:
        return params.terminal_soc_salvage_pln_kwh
    if not params.terminal_soc_salvage_auto:
        return 0.0
    buys = [
        interval.buy_price + params.import_price_adjustment_pln_kwh
        for interval in intervals
        if interval.price_is_real
    ]
    if not buys:
        return 0.0
    return max(
        0.0, min(buys) * params.eta_discharge - params.degradation_cost_pln_per_kwh
    )


def _ev_slot_costs(
    intervals: list[ModeIntervalInput], soc: float, params: ModeOptimiserParams,
    energies: list[list[float]], salvage: float,
) -> list[dict[float, tuple[float, float]]]:
    """Estimate (PLN/AC kWh, site import kWh) for each fixed-power charge option."""
    # Relax site import for the reference calculation only. The actual plan still
    # enforces physical headroom, including when the reference home load exceeds it.
    reference = replace(params, site_import_limit_kw=math.inf)
    retained_value = [salvage] * len(intervals)
    next_deficit_value = salvage
    export_value = salvage
    for i in reversed(range(len(intervals))):
        slot = intervals[i]
        if slot.price_is_real and params.export_enabled:
            export_value = max(export_value, slot.sell_price * params.eta_discharge)
        retained_value[i] = max(next_deficit_value, export_value)
        if slot.price_is_real and slot.load_energy_kwh > slot.pv_energy_kwh:
            next_deficit_value = max(
                salvage,
                (slot.buy_price + params.import_price_adjustment_pln_kwh) * params.eta_discharge,
            )

    def transition(slot: ModeIntervalInput, soc_kwh: float, ev_kwh: float) -> NativeTransition:
        return predict_transition(
            soc_start_kwh=soc_kwh,
            net_demand_kwh=slot.load_energy_kwh - slot.pv_energy_kwh + ev_kwh,
            pv_energy_kwh=slot.pv_energy_kwh, dt_hours=slot.dt_hours,
            mode=Mode.LOCAL_MSC, commanded_battery_kwh=0, params=reference,
        )

    results = []
    for i, slot in enumerate(intervals):
        buy = slot.buy_price + params.import_price_adjustment_pln_kwh
        baseline = transition(slot, soc, 0)
        costs = {}
        for energy in energies[i]:
            charging = transition(slot, soc, energy)
            cost = (
                (charging.grid_import_kwh - baseline.grid_import_kwh) * buy
                + (baseline.grid_export_kwh - charging.grid_export_kwh) * slot.sell_price
                + (baseline.soc_kwh_end - charging.soc_kwh_end) * retained_value[i]
                + (
                    charging.battery_charge_kwh + charging.battery_discharge_kwh
                    - baseline.battery_charge_kwh - baseline.battery_discharge_kwh
                ) * params.degradation_cost_pln_per_kwh
            )
            if cost <= params.ev_optional_value_pln_kwh * energy + 1e-8:
                costs[energy] = (cost / energy, charging.grid_import_kwh)
        results.append(costs)
        soc = baseline.soc_kwh_end
    return results


def _overnight_ev_schedule(
    intervals: list[ModeIntervalInput], params: ModeOptimiserParams,
) -> tuple[dict[int, float], Counter[str]]:
    """Reserve the cheapest published pre-opening slots, independent of battery dispatch."""
    eligible: list[int] = []
    excluded: Counter[str] = Counter()
    for i, slot in enumerate(intervals):
        if not slot.ev_required_soon:
            continue
        if not slot.ev_available:
            excluded["unavailable"] += 1
        elif not slot.price_is_real:
            excluded["unpublished tariff"] += 1
        elif slot.buy_price > params.ev_optional_value_pln_kwh:
            excluded["above tariff cap"] += 1
        elif slot.load_energy_kwh / slot.dt_hours + params.ev_charge_power_kw > (
            params.site_import_limit_kw + 1e-8
        ):
            excluded["insufficient import headroom"] += 1
        else:
            eligible.append(i)

    # Within a tariff, prefer continuing a session or starting a longer block.
    block_length: dict[int, int] = {}
    for i in reversed(eligible):
        block_length[i] = 1
        if i + 1 in block_length and intervals[i + 1].buy_price == intervals[i].buy_price:
            block_length[i] += block_length[i + 1]
    selected: set[int] = set()

    def priority(i: int) -> tuple[bool, float, bool, int, int]:
        return (
            not intervals[i].ev_must_charge,
            i if params.ev_force_charge else intervals[i].buy_price,
            i - 1 not in selected and i + 1 not in selected,
            -block_length[i], i,
        )

    need = params.ev_target_ac_kwh if params.ev_force_charge else params.ev_minimum_ac_kwh
    while eligible:
        i = min(eligible, key=priority)
        if need <= 1e-8 and not intervals[i].ev_must_charge:
            break
        selected.add(i)
        eligible.remove(i)
        need -= params.ev_charge_power_kw * intervals[i].dt_hours

    schedule = {}
    remaining = params.ev_target_ac_kwh
    for i in sorted(selected):
        if remaining <= 1e-8:
            break
        schedule[i] = min(remaining, params.ev_charge_power_kw * intervals[i].dt_hours)
        remaining -= schedule[i]
    return schedule, excluded


def optimise_modes(
    intervals: list[ModeIntervalInput],
    soc_start_kwh: float,
    params: ModeOptimiserParams,
    *,
    solver: pulp.LpSolver | None = None,
    msg: bool = False,
) -> ModeOptimiseResult:
    """Solve the rolling horizon with only local, grid-charge, and export decisions."""
    if not intervals or any(interval.dt_hours <= 0 for interval in intervals):
        return ModeOptimiseResult(status="error", objective_pln=None, solver="none")

    fingerprint = hashlib.sha256(json.dumps(
        {"intervals": [asdict(i) for i in intervals], "params": asdict(params),
         "soc_start_kwh": soc_start_kwh}, sort_keys=True
    ).encode()).hexdigest()
    overnight_kwh: dict[int, float] = {}
    overnight_limits: Counter[str] = Counter()
    overnight = params.ev_joint and any(slot.ev_required_soon for slot in intervals)
    if overnight:
        overnight_kwh, overnight_limits = _overnight_ev_schedule(intervals, params)
        delivered = sum(overnight_kwh.values())
        intervals = [
            replace(slot, load_energy_kwh=slot.load_energy_kwh + overnight_kwh.get(i, 0.0),
                    ev_available=False) if slot.ev_required_soon else slot
            for i, slot in enumerate(intervals)
        ]
        remaining = max(0.0, params.ev_target_ac_kwh - delivered)
        params = replace(
            params, ev_joint=remaining > 1e-6 and any(s.ev_available for s in intervals),
            ev_target_ac_kwh=remaining,
            ev_minimum_ac_kwh=max(0.0, params.ev_minimum_ac_kwh - delivered),
        )
    elif not params.ev_joint:
        intervals = _with_fixed_ev_slots(intervals, params)
    started = time.perf_counter()
    problem = pulp.LpProblem("mode_energy_optimizer", pulp.LpMinimize)
    soc: list[pulp.LpVariable] = []
    local_charge: list[pulp.LpVariable] = []
    local_discharge: list[pulp.LpVariable] = []
    grid_charge: list[pulp.LpVariable] = []
    export_discharge: list[pulp.LpVariable] = []
    grid_import: list[pulp.LpVariable] = []
    grid_export: list[pulp.LpVariable] = []
    grid_charge_mode: list[pulp.LpVariable] = []
    export_mode: list[pulp.LpVariable] = []
    pv_export_mode: list[pulp.LpVariable] = []
    grid_charge_start: list[pulp.LpVariable] = []
    export_start: list[pulp.LpVariable] = []
    pv_export_start: list[pulp.LpVariable] = []
    ev_minimum: list[pulp.LpVariable] = []
    ev_opportunistic: list[pulp.LpVariable] = []
    reserve_available: list[pulp.LpVariable | pulp.LpAffineExpression | float] = []
    ev_energies: list[pulp.LpAffineExpression] = []
    ev_cases: list[list[tuple[float, pulp.LpAffineExpression | pulp.LpVariable | float]]] = []
    full_energy = params.ev_charge_power_kw * max(i.dt_hours for i in intervals)
    full_count = int((params.ev_target_ac_kwh + 1e-8) / full_energy) if full_energy > 0 else 0
    first_energy = params.ev_charge_power_kw * intervals[0].dt_hours
    remainder = max(0.0, params.ev_target_ac_kwh - full_count * full_energy)
    if params.ev_joint and any(
        abs(i.dt_hours * params.ev_charge_power_kw - full_energy) > 1e-9
        for i in intervals[1:]
    ):
        return ModeOptimiseResult(status="error", objective_pln=None, solver="invalid_ev_grid")

    salvage = terminal_salvage_price(params, intervals)
    ev_options: list[list[tuple[float, bool]]] = []
    ev_costs: list[dict[float, tuple[float, float]]] = []
    ev_candidates: set[int] = set()
    if params.ev_joint:
        option_energies = []
        for i, slot in enumerate(intervals):
            full_kwh = params.ev_charge_power_kw * slot.dt_hours
            options = [(remainder, False)]
            if first_energy < full_energy - 1e-8:
                if i == 0:
                    options = [(params.ev_target_ac_kwh, False)]
                elif params.ev_target_ac_kwh >= first_energy:
                    options.append(((params.ev_target_ac_kwh - first_energy) % full_energy, True))
            partial_options = [(energy, first_on) for energy, first_on in options
                               if 1e-8 < energy < full_kwh - 1e-8]
            ev_options.append(partial_options)
            energies = [energy for energy, _ in partial_options]
            if 1e-8 < full_kwh <= params.ev_target_ac_kwh + 1e-8:
                energies.append(full_kwh)
            option_energies.append(energies if slot.ev_available else [])
        ev_costs = _ev_slot_costs(intervals, soc_start_kwh, params, option_energies, salvage)
        ev_candidates = candidate_indices(
            intervals, {i: min(cost for cost, _ in costs.values())
                        for i, costs in enumerate(ev_costs) if costs},
            full_count + int(remainder > 1e-8) + 1,
        )
    required = params.ev_target_ac_kwh if params.ev_force_charge else params.ev_minimum_ac_kwh
    ev_value = params.ev_optional_value_pln_kwh
    ev_taper = ev_value - min(ev_value, params.ev_cheap_price_pln_kwh)
    ev_slot_values = [
        ev_value if params.ev_force_charge else ev_value - slot.ev_top_up_progress * ev_taper
        for slot in intervals
    ]

    def apply_ev_cap(index: int, energy: float, choice: pulp.LpVariable) -> None:
        cost, estimated_import = ev_costs[index][energy]
        cutoff = ev_slot_values[index]
        if cost > cutoff + 1e-8:
            if required <= 1e-5:
                problem.addConstraint(choice == 0)
            else:
                # A fixed-power slot may finish readiness even if it delivers
                # slightly more than the remaining requirement.
                problem.addConstraint(
                    pulp.lpSum(ev_energies)
                    <= required - 1e-5 + params.ev_target_ac_kwh * (1 - choice)
                )
            cutoff = ev_value
        slot = intervals[index]
        if slot.buy_price + params.import_price_adjustment_pln_kwh > cutoff + 1e-8:
            # A discounted slot cannot fall back to additional high-price grid
            # power if the joint schedule uses a different battery SoC.
            problem.addConstraint(
                grid_import[index] <= estimated_import
                + params.site_import_limit_kw * slot.dt_hours * (1 - choice)
            )

    def variable(name: str, index: int, upper: float | None = None) -> pulp.LpVariable:
        return problem.add_variable(f"{name}_{index}", lowBound=0, upBound=upper)

    def _fixed(name: str, index: int, value: float) -> pulp.LpVariable:
        return problem.add_variable(f"{name}_fixed_{index}", lowBound=value, upBound=value)

    def _zero(name: str, index: int) -> pulp.LpVariable:
        return problem.add_variable(f"{name}_zero_{index}", lowBound=0, upBound=0)

    for i, interval in enumerate(intervals):
        dt_h = interval.dt_hours
        ev_energy = params.ev_charge_power_kw * dt_h
        ev_load = (
            ev_energy if (params.ev_joint and interval.ev_available)
            or interval.ev_minimum or interval.ev_opportunistic else 0.0
        )
        has_real_future = any(item.price_is_real for item in intervals[i + 1 :])
        start = dt.datetime.fromisoformat(interval.interval_start)
        daylight = solar_possible(start, params.pv_lat, params.pv_lon) or solar_possible(
            start + dt.timedelta(hours=dt_h), params.pv_lat, params.pv_lon
        )
        strategy_allowed = (
            not daylight and interval.pv_energy_kwh <= 0.01 * dt_h
            if params.charge_strategy == "legacy_grid_first"
            else params.charge_strategy == "pv_first" and params.pv_first_verified
            and (interval.pv_energy_kwh > 0.01 * dt_h or params.pv_first_night_verified)
        )
        can_grid_charge = (
            strategy_allowed
            and
            params.grid_charge_enabled
            and interval.price_is_real
            and has_real_future
            and (params.charge_strategy == "pv_first"
                 or interval.pv_energy_kwh <= interval.load_energy_kwh + ev_load + 1e-9)
        )
        can_export = params.export_enabled and interval.price_is_real
        soc.append(
            problem.add_variable(
                f"soc_{i}",
                lowBound=params.battery_hard_min_kwh,
                upBound=min(params.battery_capacity_kwh, params.soc_max_kwh),
            )
        )
        local_charge.append(variable("local_charge", i, params.max_charge_kw * dt_h))
        local_discharge.append(variable("local_discharge", i, params.max_discharge_kw * dt_h))
        grid_charge.append(variable("grid_charge", i, params.max_charge_kw * dt_h))
        export_discharge.append(variable("export_discharge", i, params.max_discharge_kw * dt_h))
        grid_import.append(variable("grid_import", i, params.site_import_limit_kw * dt_h))
        grid_export.append(variable("grid_export", i, params.site_export_limit_kw * dt_h))
        grid_charge_mode.append(
            problem.add_variable(f"grid_charge_mode_{i}", cat="Binary")
            if can_grid_charge
            else _zero("grid_charge_mode", i)
        )
        export_mode.append(
            problem.add_variable(f"export_mode_{i}", cat="Binary")
            if can_export
            else _zero("export_mode", i)
        )
        pv_export_mode.append(
            problem.add_variable(f"pv_export_mode_{i}", cat="Binary")
            if can_export and interval.sell_price > 0
            and interval.pv_energy_kwh > interval.load_energy_kwh + 1e-6
            else _zero("pv_export_mode", i)
        )
        # Session starts are implied by adjacent binary modes. They can remain
        # continuous, avoiding two additional integer variables per interval.
        grid_charge_start.append(variable("grid_charge_start", i, 1.0))
        export_start.append(variable("export_start", i, 1.0))
        pv_export_start.append(variable("pv_export_start", i, 1.0))
        if params.ev_joint:
            costs = ev_costs[i] if i in ev_candidates else {}
            cutoff = ev_slot_values[i]
            ev_buy = interval.buy_price + params.import_price_adjustment_pln_kwh

            full = (
                problem.add_variable(f"ev_full_{i}", cat="Binary")
                if ev_energy in costs
                else _zero("ev_full", i)
            )
            if ev_energy in costs:
                apply_ev_cap(i, ev_energy, full)
            finals: list[tuple[float, pulp.LpVariable]] = []
            for index, (energy, first_on) in enumerate(ev_options[i]):
                if energy not in costs:
                    continue
                choice = problem.add_variable(f"ev_final_{i}_{index}", cat="Binary")
                if i > 0 and first_energy < full_energy - 1e-8:
                    problem += choice <= (ev_minimum[0] if first_on else 1 - ev_minimum[0])
                problem += pulp.lpSum(ev_energies) >= (params.ev_target_ac_kwh - energy) * choice
                finals.append((energy, choice))
                apply_ev_cap(i, energy, choice)
            partial = variable("ev_final", i, 1.0)
            problem += partial == pulp.lpSum(choice for _, choice in finals)
            ev_minimum.append(full)
            ev_opportunistic.append(partial)
            problem += full + partial <= 1
            if interval.ev_must_charge and ev_buy <= cutoff and any(
                cost <= cutoff + 1e-8 and imported <= params.site_import_limit_kw * dt_h
                for cost, imported in costs.values()
            ):
                problem += full + partial == 1
            # A short slot is possible only when completing the full target.
            ev_energies.append(ev_energy * full + pulp.lpSum(
                energy * choice for energy, choice in finals
            ))
            cases: list[tuple[float, pulp.LpAffineExpression | pulp.LpVariable | float]] = [
                (0.0, 1 - full - partial)
            ]
            if ev_energy in costs:
                cases.append((ev_energy, full))
            cases.extend(finals)
            ev_cases.append(cases)
        else:
            ev_minimum.append(
                _fixed("ev_minimum", i, 1.0) if interval.ev_minimum else _zero("ev_minimum", i)
            )
            ev_opportunistic.append(
                _fixed("ev_opportunistic", i, 1.0)
                if interval.ev_opportunistic else _zero("ev_opportunistic", i)
            )
            ev_energies.append(ev_energy * (ev_minimum[i] + ev_opportunistic[i]))
            ev_cases.append([(ev_load, 1.0)])
        if i == 0:
            reserve_available.append(max(0.0, soc_start_kwh - params.soc_min_kwh))
        elif soc_start_kwh >= params.soc_min_kwh:
            # The operating-reserve constraint keeps this nonnegative throughout
            # normal operation; no binary is needed for max(0, previous - reserve).
            reserve_available.append(soc[i - 1] - params.soc_min_kwh)
        else:
            reserve_available.append(variable("reserve_available", i))

    objective_terms: list[pulp.LpAffineExpression | float] = []

    for i, interval in enumerate(intervals):
        dt_h = interval.dt_hours
        ev_energy = params.ev_charge_power_kw * dt_h
        ev_on = ev_minimum[i] + ev_opportunistic[i]
        local_mode = 1 - grid_charge_mode[i] - export_mode[i] - pv_export_mode[i]
        previous = soc_start_kwh if i == 0 else soc[i - 1]
        max_energy = max(
            params.battery_capacity_kwh,
            params.site_import_limit_kw * dt_h,
            params.site_export_limit_kw * dt_h,
            interval.pv_energy_kwh + interval.load_energy_kwh + ev_energy,
            1.0,
        )
        big_m = 4.0 * max_energy + params.battery_capacity_kwh
        load = interval.load_energy_kwh + ev_energies[i]

        problem += (
            grid_charge_mode[i] + export_mode[i] + pv_export_mode[i] <= 1
        ), f"one_mode_{i}"
        # This option suspends storage of a forecast PV surplus. No battery power
        # setpoint and no minimum meter-export rate: the inverter follows reality.
        problem += load <= interval.pv_energy_kwh + big_m * (1 - pv_export_mode[i])
        problem += grid_import[i] <= params.site_import_limit_kw * dt_h * (1 - pv_export_mode[i])
        previous_grid_charge_mode = 0 if i == 0 else grid_charge_mode[i - 1]
        previous_export_mode = 0 if i == 0 else export_mode[i - 1]
        for mode_variable, previous_mode, session_start, name in (
            (
                grid_charge_mode[i],
                previous_grid_charge_mode,
                grid_charge_start[i],
                "grid_charge",
            ),
            (export_mode[i], previous_export_mode, export_start[i], "export"),
            (pv_export_mode[i], 0 if i == 0 else pv_export_mode[i - 1],
             pv_export_start[i], "pv_export"),
        ):
            problem += session_start >= mode_variable - previous_mode, f"{name}_start_lower_{i}"
            problem += session_start <= mode_variable, f"{name}_start_current_{i}"
            problem += session_start <= 1 - previous_mode, f"{name}_start_previous_{i}"
        problem += local_charge[i] <= params.max_charge_kw * dt_h * local_mode
        problem += local_discharge[i] <= params.max_discharge_kw * dt_h * local_mode
        problem += grid_charge[i] <= params.max_charge_kw * dt_h * grid_charge_mode[i]
        problem += export_discharge[i] <= params.max_discharge_kw * dt_h * export_mode[i]
        problem += grid_charge[i] >= params.minimum_action_power_kw * dt_h * grid_charge_mode[i]
        problem += (
            grid_charge[i]
            >= params.minimum_meter_effect_power_kw
            * params.eta_charge
            * dt_h
            * grid_charge_mode[i]
        )
        problem += (
            export_discharge[i]
            >= params.minimum_action_power_kw * dt_h * export_mode[i]
        )
        problem += (
            soc[i]
            == previous
            + local_charge[i]
            + grid_charge[i]
            - local_discharge[i]
            - export_discharge[i]
        ), f"soc_balance_{i}"
        reserve_floor = min(soc_start_kwh, params.soc_min_kwh)
        problem += soc[i] >= reserve_floor, f"operating_reserve_{i}"
        available = reserve_available[i]
        if i > 0 and soc_start_kwh < params.soc_min_kwh:
            above_reserve = problem.add_variable(f"above_reserve_{i}", cat="Binary")
            reserve_gap = previous - params.soc_min_kwh
            problem += available >= reserve_gap
            problem += available <= reserve_gap + big_m * (1 - above_reserve)
            problem += available <= big_m * above_reserve
            problem += reserve_gap <= big_m * above_reserve
            problem += reserve_gap >= -big_m * (1 - above_reserve)
        problem += (
            local_discharge[i] + export_discharge[i] <= available
        ), f"discharge_above_reserve_{i}"
        problem += (
            soc[i]
            <= params.soc_max_kwh + big_m * (1 - grid_charge_mode[i])
        ), f"grid_charge_ceiling_{i}"

        # PV and battery share the signed AC bridge, not the site's meter cap.
        raw_output = (
            interval.pv_energy_kwh * (
                1 - grid_charge_mode[i] if params.charge_strategy == "legacy_grid_first" else 1
            )
            - (local_charge[i] + grid_charge[i]) / params.eta_charge
            + (local_discharge[i] + export_discharge[i]) * params.eta_discharge
        )
        clipped = variable("pv_clipped", i, interval.pv_energy_kwh)
        output = raw_output - clipped
        problem += (
            grid_import[i]
            - grid_export[i]
            == load - output
        ), f"meter_balance_{i}"

        limiter = problem.add_variable(f"native_limiter_{i}", cat="Binary")
        clipping = problem.add_variable(f"pv_clipping_{i}", cat="Binary")
        problem += limiter <= local_mode
        native_charge_caps = []
        native_discharge_caps = []
        for case_index, (case_energy, selected) in enumerate(ev_cases[i]):
            charge_cap, discharge_cap = native_case(
                problem, name=f"{i}_{case_index}", selected=selected,
                load=interval.load_energy_kwh + case_energy, pv=interval.pv_energy_kwh,
                output=output, clipped=clipped, local_mode=local_mode,
                grid_charge_mode=grid_charge_mode[i], local_charge=local_charge[i],
                local_discharge=local_discharge[i], export_discharge=export_discharge[i],
                grid_import=grid_import[i], grid_export=grid_export[i], available=available,
                previous=previous, params=params, dt_h=dt_h, soc_start=soc_start_kwh, big_m=big_m,
                limiter=limiter, clipping=clipping,
            )
            native_charge_caps.append(charge_cap * selected)
            native_discharge_caps.append(discharge_cap * selected)
        # The EV cases form a partition. These valid weighted bounds also hold
        # for fractional choices, where separate big-M case bounds are weak.
        problem += local_charge[i] <= pulp.lpSum(native_charge_caps)
        problem += local_discharge[i] <= pulp.lpSum(native_discharge_caps)

        # Grid charging is permitted only when current PV does not create a site surplus.
        problem += (
            grid_export[i] <= params.site_export_limit_kw * dt_h * (1 - grid_charge_mode[i])
        )
        problem += (
            grid_import[i]
            >= params.minimum_meter_effect_power_kw * dt_h * grid_charge_mode[i]
        )
        if (params.charge_strategy != "pv_first"
                and interval.pv_energy_kwh > interval.load_energy_kwh + 1e-9):
            problem += grid_charge_mode[i] <= ev_on

        # Reserve full no-PV headroom: no independently verified global import clamp.
        # A finishing EV slot draws full power until the car stops. Meter energy
        # uses the actual remainder, but a battery command must fit while both run.
        peak_extra = ev_energy - overnight_kwh[i] if i in overnight_kwh else 0.0
        problem += grid_charge[i] / params.eta_charge <= (
            params.site_import_limit_kw * dt_h - load - peak_extra
            + big_m * (1 - grid_charge_mode[i])
        )
        if params.inverter_limit_kw is not None:
            problem += grid_charge[i] <= (
                params.inverter_limit_kw * dt_h * params.eta_charge
            )
        if params.charge_strategy == "pv_first":
            # Only the characterized PV-below-target region. Excess/low target stays MSC.
            problem += grid_charge[i] >= (
                interval.pv_energy_kwh + params.minimum_meter_effect_power_kw * dt_h
            ) * params.eta_charge * grid_charge_mode[i]

        # Export command energy is total battery-side discharge. It first supplies net
        # site demand, then produces meter export, matching the physical controller.
        problem += grid_import[i] <= params.site_import_limit_kw * dt_h * (1 - export_mode[i])
        problem += (
            grid_export[i]
            >= params.minimum_meter_effect_power_kw * dt_h * export_mode[i]
        )

        problem += ev_minimum[i] + ev_opportunistic[i] <= 1
        if not params.ev_joint:
            problem += (
                grid_import[i]
                <= params.site_import_limit_kw * dt_h * (1 - ev_opportunistic[i])
            ), f"opportunistic_ev_no_import_{i}"
        if params.inverter_limit_kw is not None:
            problem += (
                output >= -params.inverter_limit_kw * dt_h
            ), f"inverter_limit_{i}"
            problem += (
                output <= params.inverter_limit_kw * dt_h
            ), f"inverter_export_limit_{i}"

        buy = interval.buy_price + params.import_price_adjustment_pln_kwh
        throughput = local_charge[i] + local_discharge[i] + grid_charge[i] + export_discharge[i]
        objective_terms.extend(
            [
                grid_import[i] * buy,
                -grid_export[i] * interval.sell_price,
                throughput * params.degradation_cost_pln_per_kwh,
                (grid_charge[i] + export_discharge[i]) * params.activation_margin_pln_kwh,
                (grid_charge_start[i] + export_start[i] + pv_export_start[i])
                * params.fixed_activation_cost_pln,
                grid_charge[i] * params.grid_charge_margin_pln_kwh,
                export_discharge[i] * params.minimum_export_spread_pln_kwh,
                (0 if params.ev_joint else ev_opportunistic[i])
                * i
                * dt_h
                * params.ev_early_start_value_pln_per_hour,
            ]
        )
    assigned_minimum = sum(1 for interval in intervals if interval.ev_minimum)
    assigned_opportunistic = sum(1 for interval in intervals if interval.ev_opportunistic)
    readiness_terms: list[pulp.LpAffineExpression] = []
    if params.ev_joint:
        problem += pulp.lpSum(ev_opportunistic) <= 1
        total_ev = pulp.lpSum(ev_energies)
        problem += total_ev <= params.ev_target_ac_kwh
        active = [
            i for i, slot in enumerate(intervals)
            if slot.ev_readiness_active or params.ev_force_charge
        ]
        for i in active:
            shortfall = variable("ev_readiness_shortfall", i, required)
            problem += shortfall >= required - pulp.lpSum(ev_energies[:i + 1])
            readiness_terms.append(shortfall * intervals[i].dt_hours)
        if not active:
            shortfall = variable("ev_deadline_shortfall", 0, required)
            problem += shortfall >= required - total_ev
            readiness_terms.append(shortfall * intervals[0].dt_hours)
        # Charge before the window opens rather than during its first interval.
        first_ready = active[0] if active else 0
        if first_ready > 0 and not params.ev_force_charge:
            shortfall = variable("ev_opening_shortfall", 0, required)
            problem += shortfall >= required - pulp.lpSum(ev_energies[:first_ready])
            readiness_terms.append(shortfall * intervals[0].dt_hours)
        objective_terms.append(-pulp.lpDot(ev_energies, ev_slot_values))
    else:
        problem += pulp.lpSum(ev_minimum) == assigned_minimum, "ev_minimum_slots"
        problem += pulp.lpSum(ev_opportunistic) == assigned_opportunistic, "ev_opportunistic_slots"
    if params.preserve_terminal_soc:
        problem += soc[-1] >= soc_start_kwh, "terminal_preserve"
    if (
        not params.ev_joint and params.ev_opportunistic_terminal_soc_kwh > 0
        and assigned_opportunistic > 0
    ):
        problem += soc[-1] >= params.ev_opportunistic_terminal_soc_kwh
        for charge_variable in grid_charge:
            problem += charge_variable == 0
    if salvage and not params.preserve_terminal_soc:
        objective_terms.append(-soc[-1] * salvage)
    economic_objective = pulp.lpSum(objective_terms)
    problem += economic_objective

    chosen_solver = solver or _default_solver(msg)
    total_time_limit = _solver_time_limit(chosen_solver)
    ev_schedule_fixed_after_timeout = False
    stages: list[dict[str, object]] = []
    diagnostics: dict[str, object] = {
        "solver": type(chosen_solver).__name__,
        "stages": stages, "horizon_intervals": len(intervals),
        "horizon_hours": sum(i.dt_hours for i in intervals),
        "ev_candidates": len(ev_candidates), "joint_ev": params.ev_joint,
        "total_budget_seconds": total_time_limit,
        "input_fingerprint": fingerprint,
        "optimality_scope": "joint" if params.ev_joint else "battery_with_fixed_ev",
    }
    if overnight:
        diagnostics["overnight_ev"] = {
            "scheduled_slots": len(overnight_kwh), "scheduled_kwh": sum(overnight_kwh.values()),
            "excluded_slots": dict(overnight_limits),
        }

    def solve_stage(name: str) -> pulp.LpSolveStats:
        stage_started = time.perf_counter()
        stage: dict[str, object] = {
            "name": name, "started_at": dt.datetime.now(dt.UTC).isoformat(),
            "time_limit_seconds": _solver_time_limit(chosen_solver),
            "variables": len(problem.variables()), "constraints": len(problem.constraints()),
            "integer_variables": sum(v.cat == pulp.LpInteger for v in problem.variables()),
        }
        stages.append(stage)
        stats: pulp.LpSolveStats | None = None
        try:
            stats = problem.solve(chosen_solver)
            return stats
        finally:
            version, termination, bound, stage_gap = _solver_provenance(chosen_solver, problem)
            stage.update(
                ended_at=dt.datetime.now(dt.UTC).isoformat(),
                elapsed_ms=_milliseconds(stage_started),
                problem_status=stats.status_str if stats else "solver_error",
                solution_status=_solution_status(stats) if stats else "No Solution Found",
                solver_version=version,
                termination=_termination_status(stats) if stats else termination,
                best_bound=bound, gap=stage_gap,
                incumbent=(_optional_expression_value(problem.objective)
                           if stats is not None and stats.has_solution else None),
            )

    try:
        if readiness_terms and (params.ev_minimum_ac_kwh > 0 or params.ev_force_charge):
            readiness_objective = pulp.lpSum(readiness_terms)
            problem.setObjective(readiness_objective)
            stats = solve_stage("readiness")
            if (
                stats.status != pulp.LpSolveStatus.Optimal or not stats.has_solution
            ):
                return ModeOptimiseResult(
                    status="error", objective_pln=None, solver=type(chosen_solver).__name__,
                    solve_ms=_milliseconds(started), termination_status="ev_readiness_not_optimal",
                    diagnostics=diagnostics,
                )
            readiness_value = _optional_expression_value(readiness_objective)
            if readiness_value is None:
                raise pulp.PulpSolverError("Optimal readiness solve has no objective")
            problem += readiness_objective <= readiness_value + 1e-7
            problem.setObjective(economic_objective)
        if total_time_limit is not None:
            # Reserve time for an optimal battery solve with a feasible EV schedule
            # fixed if the combined combinatorial search cannot finish in budget.
            chosen_solver.timeLimit = max(
                0.01, (total_time_limit - _milliseconds(started) / 1000)
                * (0.65 if params.ev_joint and ev_candidates else 1.0)
            )
        stats = solve_stage("economic")
        if (
            params.ev_joint and ev_candidates and total_time_limit is not None
            and stats.status == pulp.LpSolveStatus.TimeLimit and stats.has_solution
            and _milliseconds(started) / 1000 < total_time_limit
        ):
            for choice in ev_minimum + ev_opportunistic:
                choice.lowBound = choice.upBound = float(round(_value(choice)))
            ev_schedule_fixed_after_timeout = True
            diagnostics["optimality_scope"] = "battery_with_feasible_ev_fixed"
            chosen_solver.timeLimit = max(
                0.01, total_time_limit - _milliseconds(started) / 1000
            )
            stats = solve_stage("fixed_ev_recovery")
    except pulp.PulpSolverError as exc:  # pragma: no cover - environment-specific
        logger.error("Mode optimiser solver error: %s", exc)
        return ModeOptimiseResult(
            status="error",
            objective_pln=None,
            solve_ms=_milliseconds(started),
            solver=type(chosen_solver).__name__,
            termination_status="solver_error",
            solver_version=_solver_log_provenance(chosen_solver)[0],
            configured_time_limit_seconds=_solver_time_limit(chosen_solver),
            diagnostics=diagnostics,
        )
    problem_status = stats.status_str
    solution_status = _solution_status(stats)
    solver_version, _, best_bound, gap = _solver_provenance(chosen_solver, problem)
    configured_time_limit = total_time_limit
    incumbent_objective = (
        _optional_expression_value(problem.objective)
        if stats.has_solution
        else None
    )
    termination_status = _termination_status(stats)
    if (
        stats.status != pulp.LpSolveStatus.Optimal or not stats.has_solution
    ):
        if stats.status == pulp.LpSolveStatus.Infeasible:
            result_status = "infeasible"
        elif stats.status == pulp.LpSolveStatus.TimeLimit and stats.has_solution:
            result_status = "feasible_timeout"
        elif stats.has_solution:
            result_status = "non_optimal"
        else:
            result_status = "error"
        logger.warning(
            "Mode optimiser rejected non-optimal result: problem_status=%s solution_status=%s",
            problem_status,
            solution_status,
        )
        return ModeOptimiseResult(
            status=result_status,
            objective_pln=None,
            solve_ms=_milliseconds(started),
            solver=type(chosen_solver).__name__,
            termination_status=termination_status,
            solution_status=solution_status,
            solver_version=solver_version,
            configured_time_limit_seconds=configured_time_limit,
            incumbent_objective_pln=incumbent_objective,
            best_bound_pln=best_bound,
            gap=gap,
            ev_schedule_fixed_after_timeout=ev_schedule_fixed_after_timeout,
            diagnostics=diagnostics,
        )

    steps: list[ModeStepResult] = []
    remaining_minimum = params.ev_minimum_ac_kwh
    for i, interval in enumerate(intervals):
        is_grid_charge = _value(grid_charge_mode[i]) > 0.5
        is_export = _value(export_mode[i]) > 0.5
        is_pv_export = _value(pv_export_mode[i]) > 0.5
        is_session_start = (
            _value(grid_charge_start[i]) > 0.5 or _value(export_start[i]) > 0.5
            or _value(pv_export_start[i]) > 0.5
        )
        mode = (Mode.GRID_CHARGE if is_grid_charge else Mode.EXPORT if is_export
                else Mode.PV_EXPORT if is_pv_export else Mode.LOCAL_MSC)
        charge = _value(local_charge[i]) + _value(grid_charge[i])
        discharge = _value(local_discharge[i]) + _value(export_discharge[i])
        ev_minimum_kwh = (
            params.ev_charge_power_kw * interval.dt_hours if interval.ev_minimum else 0.0
        )
        ev_opportunistic_kwh = (
            params.ev_charge_power_kw * interval.dt_hours if interval.ev_opportunistic else 0.0
        )
        if params.ev_joint:
            ev_minimum_kwh = min(_value(ev_energies[i]), remaining_minimum)
            remaining_minimum -= ev_minimum_kwh
            ev_opportunistic_kwh = max(0.0, _value(ev_energies[i]) - ev_minimum_kwh)
        ev_minimum_kwh += overnight_kwh.get(i, 0.0)
        import_kwh = _value(grid_import[i])
        export_kwh = _value(grid_export[i])
        expected_cost = (
            import_kwh * (interval.buy_price + params.import_price_adjustment_pln_kwh)
            - export_kwh * interval.sell_price
            + (charge + discharge) * params.degradation_cost_pln_per_kwh
            + (_value(grid_charge[i]) + _value(export_discharge[i]))
            * params.activation_margin_pln_kwh
            + float(is_session_start) * params.fixed_activation_cost_pln
            + _value(grid_charge[i]) * params.grid_charge_margin_pln_kwh
            + _value(export_discharge[i]) * params.minimum_export_spread_pln_kwh
        )
        soc_end = _value(soc[i])
        codes: list[str] = []
        if i in overnight_kwh:
            codes.append("ev_overnight_tariff")
        if ev_minimum_kwh > 1e-3:
            codes.append("ev_guaranteed")
        if ev_opportunistic_kwh > 1e-3:
            codes.append("ev_opportunistic")
        if mode is Mode.GRID_CHARGE:
            codes.append("grid_charge_arbitrage")
        elif mode is Mode.EXPORT:
            codes.append("battery_export_arbitrage")
        elif mode is Mode.PV_EXPORT:
            codes.append("pv_surplus_export_charge_ceiling")
        elif charge > 1e-3 or discharge > 1e-3:
            codes.append("self_consumption")
        elif soc_end <= params.soc_min_kwh + 1e-3:
            codes.append("reserve_hold")
        steps.append(
            ModeStepResult(
                interval_start=interval.interval_start,
                dt_hours=interval.dt_hours,
                mode=mode,
                commanded_battery_kwh=(
                    _value(grid_charge[i]) if is_grid_charge else _value(export_discharge[i])
                    if is_export
                    else 0.0
                ),
                battery_charge_kwh=charge,
                battery_discharge_kwh=discharge,
                grid_import_kwh=import_kwh,
                grid_export_kwh=export_kwh,
                soc_kwh_end=soc_end,
                soc_pct_end=(
                    100.0 * soc_end / params.battery_capacity_kwh
                    if params.battery_capacity_kwh
                    else 0.0
                ),
                expected_cost_pln=round(expected_cost, 6),
                ev_charge_kwh=ev_minimum_kwh + ev_opportunistic_kwh,
                ev_minimum_charge_kwh=ev_minimum_kwh,
                ev_opportunistic_charge_kwh=ev_opportunistic_kwh,
                reason_codes=tuple(codes),
            )
        )
    objective_value = _optional_expression_value(economic_objective)
    if objective_value is None:
        return ModeOptimiseResult(
            status="error", objective_pln=None, solve_ms=_milliseconds(started),
            termination_status="missing_objective", diagnostics=diagnostics,
        )
    return ModeOptimiseResult(
        status="optimal",
        objective_pln=objective_value,
        steps=steps,
        solve_ms=_milliseconds(started),
        solver=type(chosen_solver).__name__,
        termination_status=termination_status,
        solution_status=solution_status,
        solver_version=solver_version,
        configured_time_limit_seconds=configured_time_limit,
        incumbent_objective_pln=incumbent_objective,
        best_bound_pln=best_bound,
        gap=gap,
        ev_schedule_fixed_after_timeout=ev_schedule_fixed_after_timeout,
        diagnostics=diagnostics,
    )


async def optimise_modes_bounded(
    intervals: list[ModeIntervalInput],
    soc_start_kwh: float,
    params: ModeOptimiserParams,
) -> ModeOptimiseResult:
    """Run the production MILP off-thread with a hard solver time limit."""
    solver: pulp.LpSolver
    try:
        solver = pulp.HiGHS(
            msg=False,
            timeLimit=SOLVER_TIME_LIMIT_SECONDS,
            threads=1,
        )
        if solver.available():
            return await asyncio.to_thread(
                optimise_modes,
                intervals,
                soc_start_kwh,
                params,
                solver=solver,
            )
        logger.warning("HiGHS unavailable; falling back to CBC")
    except (AttributeError, pulp.PulpSolverError):
        logger.warning("HiGHS unavailable; falling back to CBC")

    with tempfile.NamedTemporaryFile(prefix="pvopti-cbc-", suffix=".log") as log:
        solver = pulp.COIN_CMD(
            msg=False,
            timeLimit=SOLVER_TIME_LIMIT_SECONDS,
            gapRel=0,
            gapAbs=0,
            threads=1,
            logPath=log.name,
        )
        return await asyncio.to_thread(
            optimise_modes,
            intervals,
            soc_start_kwh,
            params,
            solver=solver,
        )


def _with_fixed_ev_slots(
    intervals: list[ModeIntervalInput],
    params: ModeOptimiserParams,
) -> list[ModeIntervalInput]:
    minimum_idx, opportunistic_idx = choose_ev_slot_indices(
        intervals,
        minimum_slots=params.ev_minimum_slots,
        target_slots=params.ev_target_slots,
        ev_charge_power_kw=params.ev_charge_power_kw,
    )
    return [
        replace(
            interval,
            ev_minimum=i in minimum_idx,
            ev_opportunistic=i in opportunistic_idx,
        )
        for i, interval in enumerate(intervals)
    ]


def _value(value: pulp.LpVariable | pulp.LpAffineExpression) -> float:
    result = value.value()
    return round(float(result), 6) if result is not None else 0.0


def _milliseconds(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 3)


def _solver_time_limit(solver: pulp.LpSolver) -> float | None:
    value = getattr(solver, "timeLimit", None)
    return float(value) if isinstance(value, int | float) else None


def _optional_expression_value(expression: pulp.LpAffineExpression | None) -> float | None:
    if expression is None:
        return None
    value = pulp.value(expression)
    return float(value) if value is not None and math.isfinite(value) else None


def _solution_status(stats: pulp.LpSolveStats) -> str:
    if not stats.has_solution:
        return "No Solution Found"
    return ("Optimal Solution Found" if stats.status == pulp.LpSolveStatus.Optimal
            else "Solution Found")


def _termination_status(stats: pulp.LpSolveStats) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", stats.status.name).lower()


def _solver_provenance(
    solver: pulp.LpSolver, problem: pulp.LpProblem,
) -> tuple[str | None, str | None, float | None, float | None]:
    model = getattr(problem, "solverModel", None)
    if model is not None and hasattr(model, "getInfo"):
        try:
            info = model.getInfo()
            native = model.modelStatusToString(model.getModelStatus()).lower()
            termination = {
                "optimal": "optimal", "time limit reached": "time_limit",
                "infeasible": "infeasible", "unbounded": "unbounded",
            }.get(native, native.replace(" ", "_"))

            def finite(value: object) -> float | None:
                return (float(value) if isinstance(value, (float, int)) and math.isfinite(value)
                        else None)

            return (model.version(), termination, finite(info.mip_dual_bound), finite(info.mip_gap))
        except Exception:  # diagnostics must not change solver admission
            logger.warning("native solver diagnostics unavailable")
    return _solver_log_provenance(solver)


def _solver_log_provenance(
    solver: pulp.LpSolver,
) -> tuple[str | None, str | None, float | None, float | None]:
    log_path = getattr(solver, "optionsDict", {}).get("logPath")
    if not isinstance(log_path, str) or not Path(log_path).is_file():
        return None, None, None, None
    try:
        contents = Path(log_path).read_text(errors="replace")
    except OSError:
        return None, None, None, None

    version_match = re.search(r"^Version:\s*(\S+)", contents, re.MULTILINE)
    bound_match = re.search(r"^Lower bound:\s*([-+\d.eE]+)", contents, re.MULTILINE)
    gap_match = re.search(r"^Gap:\s*([-+\d.eE]+)", contents, re.MULTILINE)
    termination = None
    if "Stopped on time limit" in contents:
        termination = "time_limit"
    elif "Optimal solution found" in contents:
        termination = "optimal"
    elif "Problem is infeasible" in contents:
        termination = "infeasible"
    return (
        version_match.group(1) if version_match else None,
        termination,
        float(bound_match.group(1)) if bound_match else None,
        float(gap_match.group(1)) if gap_match else None,
    )


def _default_solver(msg: bool) -> pulp.LpSolver:
    for factory in (lambda: pulp.HiGHS(msg=msg), lambda: pulp.HiGHS_CMD(msg=msg)):
        try:
            candidate = factory()
            if candidate.available():
                return candidate
        except (AttributeError, pulp.PulpSolverError):
            continue
    return pulp.COIN_CMD(msg=msg, gapRel=0, gapAbs=0)
