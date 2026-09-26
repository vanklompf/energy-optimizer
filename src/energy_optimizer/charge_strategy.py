"""One fail-closed charging contract shared by model and physical control.

PV First authorization covers only PV below total charging input (no surplus
routing assumption). Nighttime behavior requires separate characterization.
"""

from __future__ import annotations

import datetime as dt
import math

from .config import (
    SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST,
    SIGENERGY_MODE_COMMAND_CHARGING_PV_FIRST,
    Settings,
)


def solar_possible(now: dt.datetime, latitude: float, longitude: float) -> bool:
    """Conservative year-round daylight envelope, including civil twilight.

    Use the longest possible day at this latitude, not measured PV (which command
    modes can suppress). An extra hour covers equation-of-time and interval edges.
    Polar/invalid coordinates fail closed. This deliberately sacrifices winter hours.
    """
    if now.tzinfo is None or not (-90 < latitude < 90 and -180 <= longitude <= 180):
        return True
    lat = math.radians(abs(latitude))
    decl = math.radians(23.45)
    cosine = (math.sin(math.radians(-6)) - math.sin(lat) * math.sin(decl)) / (
        math.cos(lat) * math.cos(decl)
    )
    if cosine <= -1:
        return True
    half_day = math.degrees(math.acos(min(1, cosine))) / 15 + 1
    utc = now.astimezone(dt.UTC)
    solar_hour = (utc.hour + utc.minute / 60 + longitude / 15) % 24
    return abs(solar_hour - 12) <= half_day


def charge_strategy_blocker(
    settings: Settings,
    now: dt.datetime,
    *,
    pv_kw: float,
    requested_kw: float,
) -> str | None:
    possible = solar_possible(now, settings.pv_lat, settings.pv_lon) or pv_kw > 0.01
    if settings.battery_control_charge_strategy == "legacy_grid_first":
        return "solar_possible_legacy_blocked" if possible else None
    if not settings.battery_control_pv_first_verified:
        return "pv_first_unverified"
    if pv_kw <= 0.01 and not settings.battery_control_pv_first_night_verified:
        return "pv_first_night_unverified"
    if pv_kw * settings.eta_charge >= requested_kw:
        return "pv_first_outside_verified_region"
    return None


def charge_observation_reason(
    *,
    settings: Settings,
    requested_kw: float,
    battery_kw: float,
    load_kw: float,
    pv_kw: float,
    grid_import_kw: float,
    grid_export_kw: float,
    site_limit_kw: float,
) -> str | None:
    """Caller must establish freshness/ownership first; never waive a safety fault."""
    deadband = settings.battery_control_deadband_kw
    values = (requested_kw, battery_kw, load_kw, pv_kw, grid_import_kw, grid_export_kw)
    if (
        any(not math.isfinite(v) for v in values)
        or min(load_kw, pv_kw, grid_import_kw, grid_export_kw) < 0
    ):
        return "charge_telemetry_invalid"
    if battery_kw < -deadband or battery_kw > requested_kw + deadband:
        return "charge_power_outside_bound"
    if grid_import_kw > site_limit_kw or grid_export_kw > deadband:
        return "charge_grid_flow_unsafe"
    if requested_kw / settings.eta_charge + load_kw > site_limit_kw + deadband:
        return "charge_pv_drop_headroom_exhausted"
    utilized_pv = pv_kw if settings.battery_control_charge_strategy == "pv_first" else 0.0
    balance = load_kw + battery_kw / settings.eta_charge - utilized_pv
    # Existing unsynchronized HA powers need a bounded residual tolerance, not
    # exact equality. Larger contradictions are never explained away as solar.
    if abs(grid_import_kw - grid_export_kw - balance) > max(0.5, deadband):
        return "charge_source_inconsistent"
    if (
        settings.battery_control_charge_strategy == "pv_first"
        and pv_kw - load_kw >= requested_kw / settings.eta_charge
        and battery_kw >= deadband
    ):
        return "solar_now_sufficient"
    return None


def charge_mode(settings: Settings) -> str:
    return (
        SIGENERGY_MODE_COMMAND_CHARGING_PV_FIRST
        if settings.battery_control_charge_strategy == "pv_first"
        else SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST
    )
