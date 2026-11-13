"""Pure domain types for stationary-battery control intents and state transitions."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum

from .capabilities import EffectiveCapabilities, quantize_power_kw
from .charge_strategy import charge_mode
from .config import Settings
from .mode_optimiser import Mode


class ControlDirection(StrEnum):
    FALLBACK = "FALLBACK"
    IDLE = "IDLE"
    CHARGE = "CHARGE"
    DISCHARGE = "DISCHARGE"
    PV_EXPORT = "PV_EXPORT"


class ControllerState(StrEnum):
    DISARMED = "DISARMED"
    PREFLIGHT = "PREFLIGHT"
    ARMED_IDLE = "ARMED_IDLE"
    ACTIVE_CHARGE = "ACTIVE_CHARGE"
    ACTIVE_DISCHARGE = "ACTIVE_DISCHARGE"
    LOCAL_PV_EXPORT = "LOCAL_PV_EXPORT"
    FALLBACK = "FALLBACK"
    LOCKOUT = "LOCKOUT"


@dataclass(frozen=True, slots=True)
class PlanModeSnapshot:
    """Mode-level planner decision needed to build one bounded control intent."""

    interval_start: dt.datetime
    dt_hours: float
    mode: Mode
    commanded_battery_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float


@dataclass(frozen=True, slots=True)
class BatteryControlIntent:
    source_run_id: str | None
    interval_start: dt.datetime
    direction: ControlDirection
    requested_power_kw: float
    cutoff_soc_pct: float
    expiry: dt.datetime
    grid_charge: bool
    export: bool
    expected_grid_direction: str | None
    expected_grid_kw_min: float | None
    expected_grid_kw_max: float | None
    expected_financial_value_pln: float | None
    reason_codes: tuple[str, ...]
    charge_mode: str | None = None

    @property
    def pv_export(self) -> bool:
        return self.direction is ControlDirection.PV_EXPORT

    @property
    def kind(self) -> str:
        return "PV_EXPORT" if self.pv_export else "GRID_CHARGE" if self.grid_charge else "EXPORT"


@dataclass(frozen=True, slots=True)
class ControlResult:
    command_id: str
    requested_state: ControllerState
    observed_state: ControllerState | None
    entity_readback: dict[str, str | float | None]
    physical_verified: bool
    retries: int
    latency_ms: float
    failure_reason: str | None
    lockout_reason: str | None
    commanded_power_kw: float | None = None


def require_neutral_before_reversal(
    current: ControlDirection, target: ControlDirection
) -> bool:
    """True when moving between charge and discharge requires a neutral dwell."""
    active = {ControlDirection.CHARGE, ControlDirection.DISCHARGE}
    return current in active and target in active and current != target


def intent_from_plan_mode(
    step: PlanModeSnapshot,
    *,
    settings: Settings,
    capabilities: EffectiveCapabilities,
    source_run_id: str | None,
    now: dt.datetime,
    expiry: dt.datetime,
    cutoff_soc_pct: float | None = None,
    expected_financial_value_pln: float | None = None,
    reason_codes: tuple[str, ...] = (),
) -> BatteryControlIntent:
    """Translate one exceptional mode command into a typed battery intent."""
    _reject_stale_or_non_current_interval(step, now=now, expiry=expiry)

    if step.dt_hours <= 0:
        raise ValueError("plan interval dt_hours must be positive")

    min_action_kw = settings.battery_control_min_command_kw
    command_kw = quantize_power_kw(step.commanded_battery_kwh / step.dt_hours)
    planned_import_kw = step.grid_import_kwh / step.dt_hours
    planned_export_kw = step.grid_export_kwh / step.dt_hours
    if (
        step.grid_import_kwh >= settings.battery_control_deadband_kw * step.dt_hours
        and step.grid_export_kwh >= settings.battery_control_deadband_kw * step.dt_hours
    ):
        raise ValueError("contradictory simultaneous import and export plan")

    cutoff = (
        settings.battery_control_max_soc_pct if cutoff_soc_pct is None else cutoff_soc_pct
    )

    if step.mode is Mode.GRID_CHARGE and not settings.battery_control_grid_charge_enabled:
        raise ValueError("GRID_CHARGE requested but its physical control gate is false")
    if step.mode in {Mode.EXPORT, Mode.PV_EXPORT} and not settings.battery_export_enabled:
        raise ValueError("EXPORT requested but its physical control gate is false")

    if step.mode is Mode.PV_EXPORT:
        # The adapter captures live SoC before writing the ceiling, and persists
        # its actual value. Zero here is no battery power request, not a limit write.
        return BatteryControlIntent(
            source_run_id=source_run_id, interval_start=step.interval_start,
            direction=ControlDirection.PV_EXPORT, requested_power_kw=0.0,
            cutoff_soc_pct=cutoff, expiry=expiry, grid_charge=False, export=False,
            expected_grid_direction=None, expected_grid_kw_min=None,
            expected_grid_kw_max=capabilities.grid_export_limit_kw,
            expected_financial_value_pln=expected_financial_value_pln,
            reason_codes=reason_codes or ("pv_surplus_export_charge_ceiling",),
        )

    meter_effect_too_small = (
        step.mode is Mode.GRID_CHARGE
        and planned_import_kw + 1e-5
        < settings.battery_control_min_actionable_meter_effect_kw
    ) or (
        step.mode is Mode.EXPORT
        and planned_export_kw + 1e-5
        < settings.battery_control_min_actionable_meter_effect_kw
    )
    if step.mode is Mode.LOCAL_MSC or command_kw < min_action_kw or meter_effect_too_small:
        return BatteryControlIntent(
            source_run_id=source_run_id,
            interval_start=step.interval_start,
            direction=ControlDirection.IDLE,
            requested_power_kw=0.0,
            cutoff_soc_pct=cutoff,
            expiry=expiry,
            grid_charge=False,
            export=False,
            expected_grid_direction=None,
            expected_grid_kw_min=None,
            expected_grid_kw_max=None,
            expected_financial_value_pln=expected_financial_value_pln,
            reason_codes=reason_codes or ("idle",),
        )

    if step.mode is Mode.GRID_CHARGE:
        return BatteryControlIntent(
            source_run_id=source_run_id,
            interval_start=step.interval_start,
            direction=ControlDirection.CHARGE,
            requested_power_kw=command_kw,
            cutoff_soc_pct=cutoff,
            expiry=expiry,
            grid_charge=True,
            export=False,
            expected_grid_direction="import",
            expected_grid_kw_min=0.0,
            expected_grid_kw_max=capabilities.grid_import_limit_kw,
            expected_financial_value_pln=expected_financial_value_pln,
            reason_codes=reason_codes or ("grid_charge_arbitrage",),
            charge_mode=charge_mode(settings),
        )

    if step.mode is not Mode.EXPORT:
        raise ValueError(f"unsupported planner mode: {step.mode}")
    export_cutoff = max(
        settings.battery_soc_min_pct,
        cutoff_soc_pct or 0.0,
    )
    return BatteryControlIntent(
        source_run_id=source_run_id,
        interval_start=step.interval_start,
        direction=ControlDirection.DISCHARGE,
        requested_power_kw=command_kw,
        cutoff_soc_pct=export_cutoff,
        expiry=expiry,
        grid_charge=False,
        export=True,
        expected_grid_direction="export",
        expected_grid_kw_min=0.0,
        expected_grid_kw_max=capabilities.grid_export_limit_kw,
        expected_financial_value_pln=expected_financial_value_pln,
        reason_codes=reason_codes or ("battery_export_arbitrage",),
    )


def _reject_stale_or_non_current_interval(
    step: PlanModeSnapshot,
    *,
    now: dt.datetime,
    expiry: dt.datetime,
) -> None:
    if now >= expiry:
        raise ValueError("control intent interval is expired")
    interval_end = step.interval_start + dt.timedelta(hours=step.dt_hours)
    if not (step.interval_start <= now < interval_end):
        raise ValueError("control intent interval is not the current plan interval")
