"""EV/PHEV flexible-load planning helpers."""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .config import Settings
from .safety import SafetyReport

EV_FULL_TARGET_SOC_PCT = 100.0


def ev_readiness_target_soc_pct(now: dt.datetime, settings: Settings) -> float:
    """Use the daytime floor while open, otherwise prepare for the morning target."""
    local = (now if now.tzinfo else now.replace(tzinfo=dt.UTC)).astimezone(ZoneInfo(settings.tz))
    if settings.ev_readiness_start_hour <= local.hour < settings.ev_readiness_end_hour:
        return settings.ev_minimum_target_soc_pct
    return settings.ev_morning_target_soc_pct


@dataclass(frozen=True, slots=True)
class EvRequirements:
    departure_at: dt.datetime
    minimum_slots: int
    target_slots: int
    minimum_shortfall_slots: int = 0
    target_shortfall_slots: int = 0
    minimum_ac_kwh: float = 0.0
    target_ac_kwh: float = 0.0
    optional_lower_band_ac_kwh: float = 0.0
    readiness_active: bool = False
    soc_pct: float | None = None


class EvSlotInterval(Protocol):
    """Interval fields the greedy EV placer needs. Matches ModeIntervalInput."""

    @property
    def interval_start(self) -> str: ...
    @property
    def buy_price(self) -> float: ...
    @property
    def pv_energy_kwh(self) -> float: ...
    @property
    def load_energy_kwh(self) -> float: ...
    @property
    def dt_hours(self) -> float: ...
    @property
    def ev_available(self) -> bool: ...
    @property
    def ev_required_soon(self) -> bool: ...
    @property
    def ev_opportunistic_allowed(self) -> bool: ...


def choose_ev_slot_indices(
    intervals: Sequence[EvSlotInterval],
    *,
    minimum_slots: int,
    target_slots: int,
    ev_charge_power_kw: float,
) -> tuple[frozenset[int], frozenset[int]]:
    """Pick EV charge intervals outside the MILP.

    Minimum (departure) slots go to the cheapest pre-departure intervals, preferring
    those already in PV surplus. Remaining opportunistic slots go to leftover
    same-day allowed intervals with the most surplus, then the cheapest buy price.
    The planner replans every 15 minutes from measured EV SoC, so this snapshot
    does not have to be jointly optimal with battery modes.
    """
    if ev_charge_power_kw <= 0 or target_slots <= 0:
        return frozenset(), frozenset()
    minimum_n = max(0, min(int(minimum_slots), int(target_slots)))
    opportunistic_n = max(0, int(target_slots) - minimum_n)

    def ev_energy(interval: EvSlotInterval) -> float:
        return ev_charge_power_kw * interval.dt_hours

    def minimum_key(index: int) -> tuple[float, float, str]:
        interval = intervals[index]
        surplus = max(0.0, interval.pv_energy_kwh - interval.load_energy_kwh)
        grid = max(0.0, ev_energy(interval) - surplus)
        return (grid * interval.buy_price, interval.buy_price, interval.interval_start)

    def opportunistic_key(index: int) -> tuple[float, float, str]:
        interval = intervals[index]
        surplus = interval.pv_energy_kwh - interval.load_energy_kwh
        return (-surplus, interval.buy_price, interval.interval_start)

    eligible_minimum = [
        i
        for i, interval in enumerate(intervals)
        if interval.ev_available and interval.ev_required_soon
    ]
    eligible_minimum.sort(key=minimum_key)
    minimum_idx = frozenset(eligible_minimum[:minimum_n])

    eligible_opportunistic = [
        i
        for i, interval in enumerate(intervals)
        if interval.ev_available
        and interval.ev_opportunistic_allowed
        and i not in minimum_idx
    ]
    eligible_opportunistic.sort(key=opportunistic_key)
    opportunistic_idx = frozenset(eligible_opportunistic[:opportunistic_n])
    return minimum_idx, opportunistic_idx


def same_day_forecast_surplus_kwh(
    now: dt.datetime,
    pv_by_start: dict[dt.datetime, float],
    load_by_start: dict[dt.datetime, float],
    *,
    tz: str,
    factor: float,
) -> float:
    """Return conservative future PV surplus remaining in the current local day."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    total = 0.0
    for start, pv_kwh in pv_by_start.items():
        aware_start = start if start.tzinfo else start.replace(tzinfo=dt.UTC)
        if aware_start < now or aware_start.astimezone(zone).date() != today:
            continue
        total += max(0.0, pv_kwh - load_by_start.get(start, 0.0))
    return total * max(0.0, min(1.0, factor))


def build_ev_requirements(
    soc_pct: float,
    now: dt.datetime,
    interval_starts: list[dt.datetime],
    settings: Settings,
    *,
    interval_hours: list[float] | None = None,
    forecast_surplus_kwh: float | None = None,
    max_opportunistic_slots: int | None = None,
) -> EvRequirements:
    """Convert vehicle SoC targets into fixed-power charging slots.

    Outside the readiness window, the morning target is due at the next opening.
    During the window, recover the daytime minimum. Additional charging toward full
    may use remaining intervals, preferring forecast solar or inexpensive grid hours.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.UTC)
    local_now = now.astimezone(ZoneInfo(settings.tz))
    departure_local = local_now.replace(
        hour=settings.ev_readiness_start_hour, minute=0, second=0, microsecond=0
    )
    readiness_active = (
        settings.ev_readiness_start_hour <= local_now.hour < settings.ev_readiness_end_hour
    )
    if local_now.hour >= settings.ev_readiness_end_hour:
        departure_local += dt.timedelta(days=1)
    departure_at = departure_local.astimezone(dt.UTC)

    slot_kwh = settings.ev_charge_power_kw * settings.step_hours
    if slot_kwh <= 0:
        return EvRequirements(departure_at, 0, 0)

    bounded_soc = max(0.0, min(100.0, soc_pct))

    def slots_for(target_pct: float) -> int:
        battery_deficit = settings.ev_capacity_kwh * max(target_pct - bounded_soc, 0.0) / 100.0
        ac_energy = battery_deficit / settings.ev_charge_efficiency
        return math.ceil(ac_energy / slot_kwh - 1e-12)

    durations = interval_hours if interval_hours is not None else [settings.step_hours] * len(
        interval_starts
    )
    available = math.floor(sum(durations) / settings.step_hours + 1e-12)
    available_soon = math.floor(sum(
        hours for start, hours in zip(interval_starts, durations, strict=True)
        if start < departure_at
    ) / settings.step_hours + 1e-12)
    target_required = slots_for(EV_FULL_TARGET_SOC_PCT)
    minimum_target = ev_readiness_target_soc_pct(now, settings)
    minimum_required = slots_for(minimum_target)
    guaranteed_slots = min(minimum_required, available_soon)
    if forecast_surplus_kwh is None:
        target_slots = min(target_required, available)
    else:
        opportunistic_slots = max(0, math.floor(forecast_surplus_kwh / slot_kwh + 1e-12))
        if max_opportunistic_slots is not None:
            opportunistic_slots = min(opportunistic_slots, max(0, max_opportunistic_slots))
        target_slots = min(target_required, available, guaranteed_slots + opportunistic_slots)
    minimum_slots = min(guaranteed_slots, target_slots)
    return EvRequirements(
        departure_at,
        minimum_slots,
        target_slots,
        minimum_shortfall_slots=max(0, minimum_required - available_soon),
        target_shortfall_slots=max(0, target_required - target_slots),
        minimum_ac_kwh=(
            settings.ev_capacity_kwh * max(minimum_target - bounded_soc, 0)
            / 100 / settings.ev_charge_efficiency
        ),
        target_ac_kwh=(
            settings.ev_capacity_kwh * (100 - bounded_soc) / 100 / settings.ev_charge_efficiency
        ),
        optional_lower_band_ac_kwh=(
            settings.ev_capacity_kwh
            * max(80 - max(bounded_soc, minimum_target), 0)
            / 100 / settings.ev_charge_efficiency
        ),
        readiness_active=readiness_active,
        soc_pct=bounded_soc,
    )


def apply_ev_shortfall_warning(
    report: SafetyReport, requirements: EvRequirements, step_minutes: int
) -> None:
    """Expose an infeasible departure target while retaining charge-now fallback slots."""
    shortfall = requirements.minimum_shortfall_slots
    if shortfall <= 0:
        return
    report.warnings.append(
        f"EV readiness shortfall: {shortfall} slots "
        f"({shortfall * step_minutes} charging minutes); availability and physical limits apply"
    )


class EvPlannedStep(Protocol):
    @property
    def interval_start(self) -> str: ...
    @property
    def dt_hours(self) -> float: ...
    @property
    def ev_charge_kwh(self) -> float: ...


def ev_commitment(
    requirements: EvRequirements, steps: Sequence[EvPlannedStep], settings: Settings,
    now: dt.datetime, *, available: bool,
) -> dict[str, Any]:
    """Persist final-schedule commitment independently of core plan confidence."""
    delivered = 0.0
    before_deadline = 0.0
    during_window = 0.0
    local_start = requirements.departure_at.astimezone(ZoneInfo(settings.tz))
    window_end = (
        local_start.replace(hour=0) + dt.timedelta(hours=settings.ev_readiness_end_hour)
    ).astimezone(dt.UTC)
    ready_at = (
        now if requirements.minimum_ac_kwh <= 1e-6 and requirements.soc_pct is not None else None
    )
    trajectory = []
    for step in steps:
        start = dt.datetime.fromisoformat(step.interval_start)
        end = start + dt.timedelta(hours=step.dt_hours)
        previous = delivered
        delivered += step.ev_charge_kwh
        if end <= requirements.departure_at:
            before_deadline += step.ev_charge_kwh
        if end <= window_end:
            during_window += step.ev_charge_kwh
        if (
            ready_at is None and delivered + 1e-6 >= requirements.minimum_ac_kwh
            and step.ev_charge_kwh > 0
        ):
            ready_at = start + dt.timedelta(
                hours=max(0.0, requirements.minimum_ac_kwh - previous) / settings.ev_charge_power_kw
            )
        trajectory.append({
            "interval_end": end.isoformat(),
            "soc_pct": min(
                100.0, (requirements.soc_pct or 0)
                + delivered * settings.ev_charge_efficiency / settings.ev_capacity_kwh * 100,
            ),
        })
    fulfilled = during_window if requirements.readiness_active else before_deadline
    shortfall = max(0.0, requirements.minimum_ac_kwh - fulfilled)
    if requirements.soc_pct is None:
        state = "unknown"
    elif requirements.minimum_ac_kwh <= 1e-6:
        state = "ready"
    elif not available:
        state = "unavailable"
    elif requirements.readiness_active:
        state = "recovering" if ready_at is not None and ready_at <= window_end else "at_risk"
    else:
        state = "feasible" if shortfall <= 1e-6 else "at_risk"
    return {
        "status": state,
        "available": available,
        "readiness_active": requirements.readiness_active,
        "ready_now": requirements.soc_pct is not None and requirements.minimum_ac_kwh <= 1e-6,
        "window_start_hour": settings.ev_readiness_start_hour,
        "window_end_hour": settings.ev_readiness_end_hour,
        "timezone": settings.tz,
        "minimum_target_soc_pct": (
            settings.ev_minimum_target_soc_pct if requirements.readiness_active
            else settings.ev_morning_target_soc_pct
        ),
        "morning_target_soc_pct": settings.ev_morning_target_soc_pct,
        "daytime_minimum_soc_pct": settings.ev_minimum_target_soc_pct,
        "deadline": requirements.departure_at.isoformat(),
        "window_end": window_end.isoformat(),
        "ready_at": ready_at.isoformat() if ready_at else None,
        "shortfall_ac_kwh": shortfall,
        "current_deficit_stored_kwh": (
            requirements.minimum_ac_kwh * settings.ev_charge_efficiency
            if requirements.soc_pct is not None else None
        ),
        "shortfall_minutes": shortfall / settings.ev_charge_power_kw * 60,
        "planned_ac_kwh": delivered,
        "soc_trajectory": trajectory if requirements.soc_pct is not None else [],
        "availability_assumption": "continued connection; replan on measured changes",
        "optimization_scope": "joint decisions over early, low-cost and solar candidate intervals",
        "policy": {
            "optional_value_pln_kwh": settings.ev_optional_value_pln_kwh,
            "full_value_pln_kwh": settings.ev_full_value_pln_kwh,
        },
    }
