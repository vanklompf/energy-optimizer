"""Read-only evidence helpers. These values never authorize or reject control."""

from __future__ import annotations

import datetime as dt
import json
import math

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .action_store import record_diagnostic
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
from .store import BatteryActionRow, BatteryCommandEvent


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
