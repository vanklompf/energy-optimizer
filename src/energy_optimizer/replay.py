"""Deterministic, planner-neutral economic replay over realized aggregate data."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .mode_optimiser import Mode, ModeOptimiserParams, predict_transition


class ReplayDecision(Protocol):
    mode: Mode
    commanded_battery_kwh: float
    ev_charge_kwh: float


@dataclass(frozen=True, slots=True)
class ReplayInterval:
    dt_hours: float
    pv_energy_kwh: float
    load_energy_kwh: float
    buy_price: float
    sell_price: float


@dataclass(frozen=True, slots=True)
class ReplayResult:
    realized_cost_pln: float
    native_cost_pln: float
    avoided_cost_pln: float
    battery_throughput_kwh: float
    ending_soc_kwh: float


def evaluate_replay(
    intervals: list[ReplayInterval],
    decisions: list[ReplayDecision],
    *,
    soc_start_kwh: float,
    params: ModeOptimiserParams,
) -> ReplayResult:
    """Evaluate decisions and a native-MSC baseline against identical realized series."""
    if len(intervals) != len(decisions):
        raise ValueError("replay intervals and decisions must have equal length")
    planned_soc = native_soc = soc_start_kwh
    realized_cost = native_cost = throughput = 0.0
    for interval, decision in zip(intervals, decisions, strict=True):
        net = interval.load_energy_kwh + decision.ev_charge_kwh - interval.pv_energy_kwh
        try:
            planned = predict_transition(
                soc_start_kwh=planned_soc,
                net_demand_kwh=net,
                pv_energy_kwh=interval.pv_energy_kwh,
                dt_hours=interval.dt_hours,
                mode=decision.mode,
                commanded_battery_kwh=decision.commanded_battery_kwh,
                params=params,
            )
        except ValueError:
            if decision.mode is Mode.LOCAL_MSC:
                raise
            planned = None
        native = predict_transition(
            soc_start_kwh=native_soc,
            net_demand_kwh=net,
            pv_energy_kwh=interval.pv_energy_kwh,
            dt_hours=interval.dt_hours,
            mode=Mode.LOCAL_MSC,
            commanded_battery_kwh=0.0,
            params=params,
        )
        # Live control accepts headroom-clamped commands if still actionable.
        if planned is not None and decision.mode in {Mode.GRID_CHARGE, Mode.EXPORT}:
            battery_energy = (
                planned.battery_charge_kwh if decision.mode is Mode.GRID_CHARGE
                else planned.battery_discharge_kwh
            )
            meter_energy = (
                planned.grid_import_kwh if decision.mode is Mode.GRID_CHARGE
                else planned.grid_export_kwh
            )
            if (
                battery_energy + 1e-6 < params.minimum_action_power_kw * interval.dt_hours
                or meter_energy + 1e-6
                < params.minimum_meter_effect_power_kw * interval.dt_hours
            ):
                planned = None
        if planned is None:
            planned = predict_transition(
                soc_start_kwh=planned_soc,
                net_demand_kwh=net,
                pv_energy_kwh=interval.pv_energy_kwh,
                dt_hours=interval.dt_hours,
                mode=Mode.LOCAL_MSC,
                commanded_battery_kwh=0.0,
                params=params,
            )
        realized_cost += (
            planned.grid_import_kwh
            * (interval.buy_price + params.import_price_adjustment_pln_kwh)
            - planned.grid_export_kwh * interval.sell_price
            + (planned.battery_charge_kwh + planned.battery_discharge_kwh)
            * params.degradation_cost_pln_per_kwh
        )
        native_cost += (
            native.grid_import_kwh
            * (interval.buy_price + params.import_price_adjustment_pln_kwh)
            - native.grid_export_kwh * interval.sell_price
            + (native.battery_charge_kwh + native.battery_discharge_kwh)
            * params.degradation_cost_pln_per_kwh
        )
        throughput += planned.battery_charge_kwh + planned.battery_discharge_kwh
        planned_soc = planned.soc_kwh_end
        native_soc = native.soc_kwh_end
    if params.terminal_soc_salvage_pln_kwh:
        terminal_value = params.terminal_soc_salvage_pln_kwh
    elif params.terminal_soc_salvage_auto and intervals:
        terminal_value = max(
            0.0,
            min(
                interval.buy_price + params.import_price_adjustment_pln_kwh
                for interval in intervals
            )
            * params.eta_discharge
            - params.degradation_cost_pln_per_kwh,
        )
    else:
        terminal_value = 0.0
    realized_cost -= planned_soc * terminal_value
    native_cost -= native_soc * terminal_value
    return ReplayResult(
        realized_cost_pln=round(realized_cost, 6),
        native_cost_pln=round(native_cost, 6),
        avoided_cost_pln=round(native_cost - realized_cost, 6),
        battery_throughput_kwh=round(throughput, 6),
        ending_soc_kwh=round(planned_soc, 6),
    )
