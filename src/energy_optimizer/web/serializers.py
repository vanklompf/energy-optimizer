"""JSON serialisers for the REST API."""

from __future__ import annotations

import datetime as dt
import json

from ..config import Settings
from ..ev import EV_FULL_TARGET_SOC_PCT, ev_readiness_target_soc_pct
from ..store import (
    EvControlStatus,
    EvTelemetry,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    Telemetry,
)


# --- serialisation helpers -------------------------------------------------
def _ev_dict(ev: EvTelemetry | None, settings: Settings, now: dt.datetime) -> dict | None:
    if ev is None:
        return None
    age = max(0.0, (now - _aware(ev.ts)).total_seconds())
    return {
        "ts": _iso(ev.ts),
        "soc_pct": ev.soc_pct,
        "charging_status": ev.charging_status,
        "charging_active": ev.charging_active,
        "plugged_in": (
            ev.charging_status is not None and ev.charging_status != settings.ev_unplugged_status
        ),
        "switch_on": ev.switch_on,
        "power_kw": ev.power_kw,
        "fault": ev.fault,
        "age_seconds": age,
        "max_age_seconds": 10 * 60,
        "stale": ev.stale or age > 10 * 60,
    }


def _ev_control_dict(
    control: EvControlStatus | None, settings: Settings, *, override_active: bool = False,
    commitment: dict | None = None,
    now: dt.datetime,
) -> dict:
    return {
        "enabled": settings.ev_control_enabled,
        "target_soc_pct": EV_FULL_TARGET_SOC_PCT,
        "override_active": override_active,
        "effective_target_soc_pct": EV_FULL_TARGET_SOC_PCT,
        "minimum_target_soc_pct": settings.ev_minimum_target_soc_pct,
        "morning_target_soc_pct": settings.ev_morning_target_soc_pct,
        "readiness_target_soc_pct": ev_readiness_target_soc_pct(now, settings),
        "departure_hour": settings.ev_departure_hour,
        "readiness_start_hour": settings.ev_readiness_start_hour,
        "readiness_end_hour": settings.ev_readiness_end_hour,
        "timezone": settings.tz,
        "commitment": commitment,
        "optional_value_pln_kwh": settings.ev_optional_value_pln_kwh,
        "full_value_pln_kwh": settings.ev_full_value_pln_kwh,
        "relay_settle_seconds": settings.ev_relay_settle_seconds,
        "relay_verify_interval_seconds": settings.ev_relay_verify_interval_seconds,
        "relay_verify_timeout_seconds": settings.ev_relay_verify_timeout_seconds,
        "relay_failure_backoff_minutes": settings.ev_relay_failure_backoff_minutes,
        "opportunistic_grid_allowed": True,
        "forecast_surplus_factor": settings.ev_forecast_surplus_factor,
        "battery_reserve_pct": settings.battery_soc_min_pct,
        "battery_hard_floor_pct": 0.0,
        "battery_full_target_pct": settings.ev_battery_full_soc_pct,
        "policy_explanation": (
            "The morning target is due when the daily window opens; the daytime minimum "
            "takes priority during the window, including urgent recovery "
            "after returning below the minimum. Charging toward 100% uses PV, reasonably "
            "priced grid energy, or stored house-battery energy above reserve when its "
            "readiness value exceeds the whole-site cost. The house battery need not "
            "reach 95% first. Value tapers above 80%; expensive top-ups may be deferred."
        ),
        "ts": _iso(control.ts) if control else None,
        "desired_on": control.desired_on if control else False,
        "planned_on": control.planned_on if control else None,
        "action": control.action if control else "none",
        "reason": control.reason if control else "no control decision yet",
    }


def _billing_meter_dict(row: PstrykMeterInterval | None) -> dict | None:
    if row is None:
        return None
    return {
        "source": "pstryk",
        "interval_start": _iso(row.interval_start),
        "interval_end": _iso(row.interval_end),
        "import_kwh": row.import_kwh,
        "export_kwh": row.export_kwh,
        "balance_kwh": row.balance_kwh,
        "settled": True,
        "fetched_at": _iso(row.fetched_at),
    }


def _telemetry_dict(t: Telemetry | None, settings: Settings, now: dt.datetime) -> dict | None:
    if t is None:
        return None
    age = max(0.0, (now - _aware(t.ts)).total_seconds())
    return {
        "ts": _iso(t.ts),
        "soc_pct": t.soc_pct,
        "batt_charge_kw": t.batt_charge_kw,
        "batt_discharge_kw": t.batt_discharge_kw,
        "pv_kw": t.pv_kw,
        "load_kw": t.load_kw,
        "grid_import_kw": t.grid_import_kw,
        "grid_export_kw": t.grid_export_kw,
        "ems_mode": t.ems_mode,
        "age_seconds": age,
        "max_age_seconds": settings.battery_control_max_telemetry_age_seconds,
        "stale": t.stale or age > settings.battery_control_max_telemetry_age_seconds,
    }


def _price_dict(p: Price | None) -> dict | None:
    if p is None:
        return None
    return {
        "interval_start": _iso(p.interval_start),
        "buy_gross": p.buy_gross,
        "sell_gross": p.sell_gross,
        "full_price": p.full_price,
        "is_cheap": p.is_cheap,
        "is_expensive": p.is_expensive,
        "source": p.source,
    }


def _run_dict(r: Run | None) -> dict | None:
    if r is None:
        return None
    safety = None
    if r.safety:
        try:
            safety = json.loads(r.safety)
        except json.JSONDecodeError:
            safety = {"raw": r.safety}
    if isinstance(safety, dict):
        # Run snapshots are planning evidence, never a live lease/watchdog evaluation.
        safety["authorization_context"] = "planning_only"
        safety["live_authorization"] = {
            "state": "not_evaluated", "lease": "not_evaluated", "watchdog": "not_evaluated",
        }
    return {
        "run_id": r.run_id,
        "ts": _iso(r.ts),
        "mode": r.mode,
        "status": r.status,
        "reason": r.reason,
        "objective_pln": r.objective_pln,
        "horizon_hours": r.horizon_hours,
        "known_price_hours": r.known_price_hours,
        "solve_ms": r.solve_ms,
        "solver_name": r.solver_name,
        "termination_status": r.termination_status,
        "solution_status": r.solution_status,
        "solver_version": r.solver_version,
        "configured_time_limit_seconds": r.configured_time_limit_seconds,
        "incumbent_objective_pln": r.incumbent_objective_pln,
        "best_bound_pln": r.best_bound_pln,
        "gap": r.gap,
        "safety": safety,
    }


def _plan_step_dict(
    s: PlanStep,
    *,
    eta_charge: float = 1.0,
    eta_discharge: float = 1.0,
) -> dict:
    dt_hours = s.dt_hours
    divisor = dt_hours if dt_hours > 0 else 1.0
    ev_charge_kwh = s.ev_charge_kwh
    try:
        reason_codes = json.loads(s.reason_codes) if s.reason_codes else []
    except json.JSONDecodeError:
        reason_codes = []
    return {
        "interval_start": _iso(s.interval_start),
        "dt_hours": dt_hours,
        "mode": s.planner_mode,
        "commanded_battery_kwh": s.commanded_battery_kwh,
        "battery_charge_kwh": s.battery_charge_kwh,
        "battery_discharge_kwh": s.battery_discharge_kwh,
        "grid_import_kwh": s.grid_import_kwh,
        "grid_export_kwh": s.grid_export_kwh,
        "soc_kwh_end": s.soc_kwh_end,
        "soc_pct_end": s.soc_pct_end,
        "expected_cost_pln": s.expected_cost_pln,
        "reason_codes": reason_codes,
        "ev_charge_kwh": ev_charge_kwh,
        "ev_planned_on": s.ev_planned_on,
        # Plan flows are stored as interval energies. *_kw is the average rate
        # held across the slot (kWh / dt_hours), not kWh labelled as kW.
        "grid_import_kw": s.grid_import_kwh / divisor,
        "grid_export_kw": s.grid_export_kwh / divisor,
        "battery_charge_kw": s.battery_charge_kwh / divisor,
        "battery_discharge_kw": s.battery_discharge_kwh / divisor,
        "ev_charge_kw": ev_charge_kwh / divisor,
    }


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return _aware(value).isoformat()


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)
