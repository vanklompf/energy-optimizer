"""Safety rules: plan status plus independent live-control authorization.

Plan statuses (``OK`` / ``LOW_CONFIDENCE`` / ``BLOCKED``) remain for recommendations.
``control_authorized`` is decided separately and is never inferred from planner flags.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from enum import StrEnum
from zoneinfo import ZoneInfo


class Status(StrEnum):
    OK = "ok"
    LOW_CONFIDENCE = "low_confidence"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class BaselineSample:
    """One local-EMS observation used to authorize supervised re-entry."""

    ts: dt.datetime
    soc_pct: float | None
    battery_kw: float | None
    pv_kw: float | None
    load_kw: float | None
    grid_import_kw: float | None
    grid_export_kw: float | None
    ems_mode: str | None
    stale: bool = False


@dataclass(frozen=True, slots=True)
class BaselineReport:
    ready: bool
    reason_codes: list[str]
    observed_seconds: float
    sample_count: int
    soc_pct: float | None
    spans_kw: dict[str, float | None]
    headroom_kw: dict[str, float]
    suggested_direction: str | None
    suggested_power_kw: float

    def as_dict(self) -> dict[str, object]:
        return {
            "ready": self.ready,
            "reason_codes": self.reason_codes,
            "observed_seconds": self.observed_seconds,
            "sample_count": self.sample_count,
            "soc_pct": self.soc_pct,
            "spans_kw": self.spans_kw,
            "headroom_kw": self.headroom_kw,
            "suggested_direction": self.suggested_direction,
            "suggested_power_kw": self.suggested_power_kw,
        }


def evaluate_reentry_baseline(
    samples: list[BaselineSample],
    *,
    direction: str,
    target_kw: float,
    min_soc_pct: float,
    max_soc_pct: float,
    max_grid_import_kw: float,
    max_grid_export_kw: float,
    battery_capacity_kwh: float | None = None,
    duration_seconds: float | None = None,
    minimum_observation_seconds: float = 30.0,
) -> BaselineReport:
    """Evaluate a stable local-MSC baseline without requiring neutral battery power."""
    direction = direction.upper()
    reasons: list[str] = []
    ordered = sorted(samples, key=lambda sample: sample.ts)
    observed_seconds = (
        max(0.0, (ordered[-1].ts - ordered[0].ts).total_seconds())
        if len(ordered) >= 2
        else 0.0
    )
    if len(ordered) < 3 or observed_seconds < minimum_observation_seconds:
        reasons.append("insufficient_observation_window")
    if any(sample.stale for sample in ordered):
        reasons.append("stale_telemetry")
    if any(sample.ems_mode != "Maximum Self Consumption" for sample in ordered):
        reasons.append("not_local_maximum_self_consumption")

    values: dict[str, list[float]] = {}
    for name in ("battery", "pv", "load", "grid_import", "grid_export"):
        field_name = "battery_kw" if name == "battery" else f"{name}_kw"
        numeric = [getattr(sample, field_name) for sample in ordered]
        if any(_is_bad_number(value) for value in numeric):
            reasons.append(f"missing_{name}")
            values[name] = []
        else:
            values[name] = [float(value) for value in numeric if value is not None]
    soc_values = [sample.soc_pct for sample in ordered]
    if any(_is_bad_number(value) for value in soc_values):
        reasons.append("missing_soc")

    spans = {
        name: max(series) - min(series) if series else None for name, series in values.items()
    }
    for name, limit in (("pv", 0.75), ("load", 0.75), ("grid_import", 0.75), ("grid_export", 0.75)):
        span = spans[name]
        if span is not None and span > limit:
            reasons.append(f"abrupt_{name}_transition")
    if spans["battery"] is not None and spans["battery"] > 0.75:
        reasons.append("abrupt_battery_transition")
    if any(
        (sample.grid_import_kw or 0.0) > 0.12 and (sample.grid_export_kw or 0.0) > 0.12
        for sample in ordered
    ):
        reasons.append("conflicting_grid_entities")

    latest = ordered[-1] if ordered else None
    import_headroom = max(
        0.0, max_grid_import_kw - ((latest.grid_import_kw or 0.0) if latest else 0.0)
    )
    export_headroom = max(
        0.0, max_grid_export_kw - ((latest.grid_export_kw or 0.0) if latest else 0.0)
    )
    local_load_headroom = max(
        0.0,
        ((latest.load_kw or 0.0) - (latest.pv_kw or 0.0)) if latest else 0.0,
    )
    headroom = {
        "import": import_headroom,
        "export": export_headroom,
        "local_load": local_load_headroom,
    }
    soc = latest.soc_pct if latest else None
    duration_hours = (duration_seconds or 0.0) / 3600.0
    charge_soc_headroom_kw = math.inf
    discharge_soc_headroom_kw = math.inf
    if battery_capacity_kwh is not None and duration_hours > 0 and soc is not None:
        charge_soc_headroom_kw = max(
            0.0, battery_capacity_kwh * (max_soc_pct - soc) / 100.0 / duration_hours
        )
        discharge_soc_headroom_kw = max(
            0.0, battery_capacity_kwh * (soc - min_soc_pct) / 100.0 / duration_hours
        )
        headroom["charge_soc"] = charge_soc_headroom_kw
        headroom["discharge_soc"] = discharge_soc_headroom_kw
    available_kw = 0.0
    if direction == "CHARGE":
        available_kw = min(import_headroom, charge_soc_headroom_kw)
        if soc is None or soc >= max_soc_pct:
            reasons.append("insufficient_charge_soc_headroom")
        elif target_kw > charge_soc_headroom_kw + 1e-9:
            reasons.append("insufficient_charge_soc_headroom")
        if target_kw > import_headroom + 1e-9:
            reasons.append("insufficient_import_headroom")
    elif direction == "DISCHARGE":
        available_kw = min(local_load_headroom, discharge_soc_headroom_kw)
        if soc is None or soc <= min_soc_pct:
            reasons.append("insufficient_discharge_soc_headroom")
        elif target_kw > discharge_soc_headroom_kw + 1e-9:
            reasons.append("insufficient_discharge_soc_headroom")
        if target_kw > local_load_headroom + 1e-9:
            reasons.append("insufficient_local_load_headroom")
    elif direction == "EXPORT":
        available_kw = min(export_headroom, discharge_soc_headroom_kw)
        if soc is None or soc <= min_soc_pct:
            reasons.append("insufficient_discharge_soc_headroom")
        elif target_kw > discharge_soc_headroom_kw + 1e-9:
            reasons.append("insufficient_discharge_soc_headroom")
        if target_kw > export_headroom + 1e-9:
            reasons.append("insufficient_export_headroom")
    else:
        reasons.append("invalid_direction")

    reasons = list(dict.fromkeys(reasons))
    suggested_power = min(target_kw, max(0.0, available_kw * 0.8))
    return BaselineReport(
        ready=not reasons,
        reason_codes=reasons,
        observed_seconds=observed_seconds,
        sample_count=len(ordered),
        soc_pct=soc,
        spans_kw=spans,
        headroom_kw=headroom,
        suggested_direction=direction if not reasons else None,
        suggested_power_kw=round(suggested_power, 3) if not reasons else 0.0,
    )


@dataclass(slots=True)
class SafetyInputs:
    telemetry_stale: bool
    telemetry_stale_reasons: list[str]
    have_current_price: bool
    have_pv_forecast: bool
    have_load_forecast: bool
    known_price_hours: float
    horizon_hours: float  # effective planned coverage; recorded for audit, not a gate
    min_price_hours: float = 0.0
    # --- live-control inputs (optional; defaults keep planning-only callers working) ---
    plan_status_ok: bool = True
    plan_age_seconds: float | None = None
    max_plan_age_seconds: float = 900.0
    current_interval_start: dt.datetime | None = None
    current_interval_end: dt.datetime | None = None
    now: dt.datetime | None = None
    current_buy_price: float | None = None
    current_sell_price: float | None = None
    current_price_is_real: bool = False
    current_price_age_seconds: float | None = None
    max_price_age_seconds: float = 3600.0
    telemetry_ages_seconds: dict[str, float | None] = field(default_factory=dict)
    max_telemetry_age_seconds: float = 120.0
    inverter_entities_available: bool = True
    ev_goal_active: bool = False
    ev_telemetry_fresh: bool = True
    lease_held: bool = False
    watchdog_healthy: bool = False
    recent_command_failures: int = 0
    max_recent_command_failures: int = 2
    soc_pct: float | None = None
    soc_update_age_seconds: float | None = None
    soc_at_boundary: bool = False
    corroborating_power_fresh: bool = True
    battery_control_enabled: bool = False
    mode_is_control: bool = False
    economic_action: bool = False  # charge/export arbitrage; idle/fallback are non-economic


@dataclass(slots=True)
class SafetyReport:
    status: Status
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    control_enabled: bool = False
    control_authorized: bool = False
    control_blockers: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "blockers": self.blockers,
            "warnings": self.warnings,
            "control_enabled": self.control_enabled,
            "control_authorized": self.control_authorized,
            "control_blockers": self.control_blockers,
        }


def evaluate(inputs: SafetyInputs) -> SafetyReport:
    blockers: list[str] = []
    warnings: list[str] = []

    if inputs.telemetry_stale:
        blockers.extend(inputs.telemetry_stale_reasons or ["telemetry stale"])
    if not inputs.have_current_price:
        blockers.append("missing Pstryk price for the current hour")

    if not inputs.have_pv_forecast:
        warnings.append("missing PV forecast; recommendation is low-confidence")
    if not inputs.have_load_forecast:
        warnings.append("missing load forecast; recommendation is low-confidence")
    # Pstryk publishes day-ahead, so forward coverage shrinking through the morning and
    # jumping again after publication is the normal cycle, not a degraded plan. Only an
    # abnormally short window indicates a publication or fetch failure. The acting
    # interval's own price is gated separately in _control_blockers.
    if inputs.known_price_hours < inputs.min_price_hours:
        warnings.append(
            f"only {inputs.known_price_hours:.0f}h of Pstryk prices; "
            f"expected at least {inputs.min_price_hours:.0f}h"
        )

    if blockers:
        status = Status.BLOCKED
    elif warnings:
        status = Status.LOW_CONFIDENCE
    else:
        status = Status.OK

    control_blockers = _control_blockers(inputs, plan_status=status)
    control_authorized = not control_blockers
    return SafetyReport(
        status=status,
        blockers=blockers,
        warnings=warnings,
        control_enabled=inputs.mode_is_control and inputs.battery_control_enabled,
        control_authorized=control_authorized,
        control_blockers=control_blockers,
    )


def _control_blockers(inputs: SafetyInputs, *, plan_status: Status) -> list[str]:
    """Machine-readable blockers for physical battery commands."""
    blockers: list[str] = []

    if not inputs.mode_is_control:
        blockers.append("mode_not_control")
    if not inputs.battery_control_enabled:
        blockers.append("battery_control_disabled")
    if not inputs.lease_held:
        blockers.append("lease_not_held")
    if not inputs.watchdog_healthy:
        blockers.append("watchdog_unhealthy")
    if inputs.recent_command_failures > inputs.max_recent_command_failures:
        blockers.append("recent_command_failures")
    if not inputs.inverter_entities_available:
        blockers.append("inverter_entities_unavailable")

    if inputs.economic_action:
        if plan_status != Status.OK or not inputs.plan_status_ok:
            blockers.append("plan_not_ok")
        if inputs.plan_age_seconds is None or inputs.plan_age_seconds > inputs.max_plan_age_seconds:
            blockers.append("plan_stale")
        if not _interval_contains_now(inputs):
            blockers.append("interval_not_current")
        if not inputs.current_price_is_real:
            blockers.append("current_price_not_real")
        if _is_bad_number(inputs.current_buy_price) or _is_bad_number(inputs.current_sell_price):
            blockers.append("current_price_unavailable")
        if (
            inputs.current_price_age_seconds is None
            or inputs.current_price_age_seconds > inputs.max_price_age_seconds
        ):
            blockers.append("current_price_stale")
        for name, age in inputs.telemetry_ages_seconds.items():
            if age is None or age > inputs.max_telemetry_age_seconds:
                blockers.append(f"telemetry_stale:{name}")
        if not _soc_fresh_for_control(inputs):
            blockers.append("soc_not_fresh")
        if inputs.ev_goal_active and not inputs.ev_telemetry_fresh:
            blockers.append("ev_telemetry_stale")
    elif inputs.soc_pct is not None and not _soc_fresh_for_control(inputs):
        # Idle/fallback skips forecast confidence but still rejects unknown SoC.
        blockers.append("soc_not_fresh")

    return blockers


def _interval_contains_now(inputs: SafetyInputs) -> bool:
    if (
        inputs.now is None
        or inputs.current_interval_start is None
        or inputs.current_interval_end is None
    ):
        return False
    return inputs.current_interval_start <= inputs.now < inputs.current_interval_end


def _soc_fresh_for_control(inputs: SafetyInputs) -> bool:
    if inputs.soc_pct is None or _is_bad_number(inputs.soc_pct):
        return False
    if inputs.soc_update_age_seconds is None:
        return False
    if inputs.soc_update_age_seconds > inputs.max_telemetry_age_seconds:
        return False
    # Boundary-pinned SoC still needs corroborating fast telemetry.
    if inputs.soc_at_boundary and not inputs.corroborating_power_fresh:
        return False
    return True


def _is_bad_number(value: float | None) -> bool:
    return value is None or isinstance(value, float) and (math.isnan(value) or math.isinf(value))


def select_current_interval(
    interval_starts: list[dt.datetime],
    *,
    now: dt.datetime,
    step_minutes: int,
    tz: str = "Europe/Warsaw",
) -> tuple[dt.datetime, dt.datetime] | None:
    """Pick the plan interval containing ``now`` (DST-aware via zoneinfo)."""
    if not interval_starts:
        return None
    zone = ZoneInfo(tz)
    local_now = now.astimezone(zone)
    step = dt.timedelta(minutes=step_minutes)
    for start in interval_starts:
        local_start = start.astimezone(zone)
        local_end = local_start + step
        if local_start <= local_now < local_end:
            return start, start + step
    return None
