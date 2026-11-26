"""Read-only evidence helpers. These values never authorize or reject control."""

from __future__ import annotations

import datetime as dt
import json
import math

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .action_store import record_diagnostic
from .capabilities import EffectiveCapabilities
from .config import Settings
from .ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    HaState,
)
from .store import BatteryActionRow, BatteryCommandEvent, Forecast, Telemetry


def limit_entities(settings: Settings) -> list[str]:
    return [settings.battery_control_charge_limit_entity,
            settings.battery_control_discharge_limit_entity,
            settings.battery_control_charge_cutoff_entity,
            settings.battery_control_discharge_cutoff_entity]


def power_snapshot(
    states: dict[str, HaState | None], settings: Settings, now: dt.datetime,
) -> dict[str, object]:
    """Native source times, displayed limits and an uncorrected power residual.

    HA values are not independent device readbacks or necessarily simultaneous.
    The raw residual deliberately makes no efficiency/plant-routing assumption.
    """
    fields = {
        "battery_power_kw": ENTITY_BATTERY_POWER, "load_kw": ENTITY_CONSUMED_POWER,
        "grid_import_kw": ENTITY_GRID_IMPORT_POWER, "grid_export_kw": ENTITY_GRID_EXPORT_POWER,
        "pv_power_kw": ENTITY_PV_POWER, "soc_pct": ENTITY_SOC,
        "charge_limit_kw": settings.battery_control_charge_limit_entity,
        "discharge_limit_kw": settings.battery_control_discharge_limit_entity,
        "charge_cutoff_pct": settings.battery_control_charge_cutoff_entity,
        "discharge_cutoff_pct": settings.battery_control_discharge_cutoff_entity,
        "backup_soc_pct": settings.battery_control_backup_soc_entity,
    }
    values = {}
    for name, entity in fields.items():
        state = states.get(entity)
        value = state.as_float() if state else None
        values[name] = value if value is not None and math.isfinite(value) else None
    battery, load, grid_in, grid_out, pv = (
        values[name] for name in (
            "battery_power_kw", "load_kw", "grid_import_kw", "grid_export_kw", "pv_power_kw",
        )
    )
    residual = (grid_in - grid_out + pv - load - battery
                if battery is not None and load is not None and grid_in is not None
                and grid_out is not None and pv is not None else None)
    return {
        "sampled_at": now.isoformat(), **values,
        "raw_power_balance_residual_kw": residual,
        "entities": {
            entity: {
                "state": state.state if state else None,
                "last_reported": state.last_reported.isoformat()
                if state and state.last_reported else None,
                "last_updated": state.last_updated.isoformat()
                if state and state.last_updated else None,
            } for entity, state in states.items()
        },
    }


def pv_first_charge_observation(
    snapshot: dict[str, object], settings: Settings, requested_kw: float,
) -> dict[str, object]:
    """Model-labelled aggregate evidence, not source attribution or curtailed PV."""
    def number(name: str) -> float | None:
        value = snapshot.get(name)
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None

    battery, load, pv, grid_in, grid_out = (
        number(name) for name in (
            "battery_power_kw", "load_kw", "pv_power_kw", "grid_import_kw", "grid_export_kw",
        )
    )
    eta = settings.eta_charge
    charge_input = battery / eta if battery is not None and battery >= 0 and eta > 0 else None
    without_pv = load + charge_input if load is not None and charge_input is not None else None
    expected_net = without_pv - pv if without_pv is not None and pv is not None else None
    measured_net = grid_in - grid_out if grid_in is not None and grid_out is not None else None
    return {
        "version": 1, "eta_charge_assumption": eta,
        "modeled_charge_input_kw": charge_input,
        "modeled_grid_without_pv_kw": without_pv,
        "modeled_net_grid_kw": expected_net,
        "measured_net_grid_kw": measured_net,
        "modeled_balance_residual_kw": measured_net - expected_net
        if measured_net is not None and expected_net is not None else None,
        "battery_tracking_error_kw": battery - requested_kw if battery is not None else None,
        "pv_exceeds_requested_charge_input": pv >= requested_kw / eta
        if pv is not None and eta > 0 else None,
    }


def record_pv_first_charge_context(
    session: Session, action_id: str, settings: Settings,
    capabilities: EffectiveCapabilities, now: dt.datetime,
) -> None:
    """Freeze bounded pre-entry references before short-lived forecasts expire.

    Forecasts are hourly energy estimates, never proof of available/curtailed PV.
    Collector samples have acquisition times, not independent device source times.
    """
    action = session.get(BatteryActionRow, action_id)
    if action is None:
        return
    hour = action.interval_start.replace(minute=0, second=0, microsecond=0)
    forecasts = list(session.scalars(select(Forecast).where(
        Forecast.run_id == action.source_run_id, Forecast.interval_start == hour,
        Forecast.kind.in_(["pv", "pv_raw", "load"]),
    )))
    reference = list(session.scalars(select(Telemetry).where(
        Telemetry.ts <= now, Telemetry.ts >= now - dt.timedelta(minutes=5),
    ).order_by(Telemetry.ts.desc()).limit(5)))
    record_diagnostic(session, action_id, {
        "phase": "pv_first_charge_context", "version": 1,
        "captured_at": now.isoformat(), "source_run_id": action.source_run_id,
        "requested_power_kw": action.requested_power_kw,
        "eta_charge_assumption": settings.eta_charge,
        "limits": capabilities.as_dict(),
        "hourly_forecasts": [
            {"kind": row.kind,
             "interval_start": row.interval_start.replace(tzinfo=dt.UTC).isoformat(),
             "energy_kwh": row.value, "confidence": row.confidence}
            for row in forecasts
        ],
        "preceding_telemetry": [{"ts": row.ts.replace(tzinfo=dt.UTC).isoformat(),
                                 "pv_kw": row.pv_kw, "load_kw": row.load_kw,
                                 "batt_charge_kw": row.batt_charge_kw,
                                 "batt_discharge_kw": row.batt_discharge_kw,
                                 "grid_import_kw": row.grid_import_kw,
                                 "grid_export_kw": row.grid_export_kw,
                                 "soc_pct": row.soc_pct, "ems_mode": row.ems_mode,
                                 "stale": row.stale} for row in reversed(reference)],
    })


def record_response_incident(
    session: Session, action_id: str, reason: str, snapshot: dict[str, object],
) -> None:
    """Freeze four preceding audit samples alongside a rejection, without recursion."""
    previous = session.scalars(select(BatteryCommandEvent).where(
        BatteryCommandEvent.action_id == action_id, BatteryCommandEvent.phase == "MONITOR",
    ).order_by(BatteryCommandEvent.created_at.desc(), BatteryCommandEvent.event_id.desc()).limit(4))
    history = []
    for event in reversed(list(previous)):
        physical = json.loads(event.physical_json or "{}")
        history.append({"event_id": event.event_id, "reason": event.reason,
                        "snapshot": physical.get("snapshot")})
    record_diagnostic(session, action_id, {
        "phase": "response_incident", "reason": reason,
        "snapshot": snapshot, "preceding_monitors": history,
        "recovery_action_id": action_id,
    })


def record_response_readmission(session: Session, action_id: str) -> None:
    """Link the first verified same-policy re-entry after failure, including restart.

    No-write cancellations do not count as response attempts. A verified re-entry
    is recovery evidence, not proof that the underlying fault has been fixed.
    """
    action = session.get(BatteryActionRow, action_id)
    if action is None:
        return
    previous = session.scalar(select(BatteryActionRow).where(
        BatteryActionRow.kind == action.kind,
        BatteryActionRow.interval_start < action.interval_start,
        or_(BatteryActionRow.status == "FAILED", BatteryActionRow.active_at.is_not(None)),
    ).order_by(BatteryActionRow.interval_start.desc()).limit(1))
    if previous is None or previous.status != "FAILED":
        return
    record_diagnostic(session, action_id, {
        "phase": "response_readmission", "failed_action_id": previous.action_id,
        "failure_reason": previous.failure_reason,
        "verified_action_id": action_id, "kind": action.kind,
    })
