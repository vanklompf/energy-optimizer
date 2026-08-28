"""Pure domain types for stationary-battery control intents and state transitions.

No Home Assistant I/O lives here. Callers translate optimiser plan flows into typed
bounded-action intents and validate direction reversals fail-closed.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum

from .config import Settings


class ControlDirection(StrEnum):
    FALLBACK = "FALLBACK"
    IDLE = "IDLE"
    CHARGE = "CHARGE"
    DISCHARGE = "DISCHARGE"


class ControllerState(StrEnum):
    DISARMED = "DISARMED"
    PREFLIGHT = "PREFLIGHT"
    ARMED_IDLE = "ARMED_IDLE"
    ACTIVE_CHARGE = "ACTIVE_CHARGE"
    ACTIVE_DISCHARGE = "ACTIVE_DISCHARGE"
    FALLBACK = "FALLBACK"
    LOCKOUT = "LOCKOUT"


@dataclass(frozen=True, slots=True)
class PlanFlowSnapshot:
    """Minimal plan-interval flows needed to build a control intent."""

    interval_start: dt.datetime
    dt_hours: float
    pv_to_battery_kwh: float
    grid_to_battery_kwh: float
    battery_to_load_kwh: float
    battery_to_grid_kwh: float
    battery_to_ev_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    pv_to_grid_kwh: float = 0.0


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


def require_neutral_before_reversal(
    current: ControlDirection, target: ControlDirection
) -> bool:
    """True when moving between charge and discharge requires a neutral dwell."""
    active = {ControlDirection.CHARGE, ControlDirection.DISCHARGE}
    return current in active and target in active and current != target


def intent_from_plan_flows(
    flows: PlanFlowSnapshot,
    *,
    settings: Settings,
    source_run_id: str | None,
    now: dt.datetime,
    expiry: dt.datetime,
    cutoff_soc_pct: float | None = None,
    expected_financial_value_pln: float | None = None,
    reason_codes: tuple[str, ...] = (),
) -> BatteryControlIntent:
    """Translate one plan interval's energy flows into a typed battery intent."""
    _reject_stale_or_non_current_interval(flows, now=now, expiry=expiry)

    if flows.dt_hours <= 0:
        raise ValueError("plan interval dt_hours must be positive")

    # Local Maximum Self Consumption owns PV charging and serving household load.
    # The planner may take over the inverter only for explicit grid arbitrage flows.
    min_action_kw = settings.battery_control_deadband_kw
    charge_kwh = flows.grid_to_battery_kwh
    export_kwh = flows.battery_to_grid_kwh
    discharge_kwh = (
        flows.battery_to_load_kwh + flows.battery_to_ev_kwh + export_kwh
        if export_kwh >= min_action_kw * flows.dt_hours
        else 0.0
    )
    charge_kw = charge_kwh / flows.dt_hours
    discharge_kw = discharge_kwh / flows.dt_hours

    if charge_kw >= min_action_kw and discharge_kw >= min_action_kw:
        raise ValueError("contradictory simultaneous charge and discharge flows")
    if (
        flows.grid_import_kwh >= min_action_kw * flows.dt_hours
        and flows.grid_export_kwh >= min_action_kw * flows.dt_hours
    ):
        raise ValueError("contradictory simultaneous import and export flows")

    cutoff = (
        settings.battery_control_max_soc_pct if cutoff_soc_pct is None else cutoff_soc_pct
    )

    if charge_kw < min_action_kw and discharge_kw < min_action_kw:
        return BatteryControlIntent(
            source_run_id=source_run_id,
            interval_start=flows.interval_start,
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

    if charge_kw >= min_action_kw:
        grid_charge = True
        if not settings.battery_control_grid_charge_enabled:
            raise ValueError(
                "grid_charge flow requested but battery_control_grid_charge_enabled is false"
            )
        return BatteryControlIntent(
            source_run_id=source_run_id,
            interval_start=flows.interval_start,
            direction=ControlDirection.CHARGE,
            requested_power_kw=charge_kw,
            cutoff_soc_pct=cutoff,
            expiry=expiry,
            grid_charge=grid_charge,
            export=False,
            expected_grid_direction="import" if grid_charge else None,
            expected_grid_kw_min=0.0 if grid_charge else None,
            expected_grid_kw_max=(
                settings.battery_control_max_grid_import_kw if grid_charge else None
            ),
            expected_financial_value_pln=expected_financial_value_pln,
            reason_codes=reason_codes or ("grid_charge_arbitrage",),
        )

    export = True
    if not settings.battery_export_enabled:
        raise ValueError("export flow requested but battery_export_enabled is false")
    return BatteryControlIntent(
        source_run_id=source_run_id,
        interval_start=flows.interval_start,
        direction=ControlDirection.DISCHARGE,
        requested_power_kw=discharge_kw,
        cutoff_soc_pct=settings.battery_control_min_soc_pct
        if cutoff_soc_pct is None
        else cutoff_soc_pct,
        expiry=expiry,
        grid_charge=False,
        export=export,
        expected_grid_direction="export" if export else None,
        expected_grid_kw_min=0.0 if export else None,
        expected_grid_kw_max=(
            settings.battery_control_max_grid_export_kw if export else None
        ),
        expected_financial_value_pln=expected_financial_value_pln,
        reason_codes=reason_codes or ("battery_export_arbitrage",),
    )


def _reject_stale_or_non_current_interval(
    flows: PlanFlowSnapshot,
    *,
    now: dt.datetime,
    expiry: dt.datetime,
) -> None:
    if now >= expiry:
        raise ValueError("control intent interval is expired")
    interval_end = flows.interval_start + dt.timedelta(hours=flows.dt_hours)
    if not (flows.interval_start <= now < interval_end):
        raise ValueError("control intent interval is not the current plan interval")
