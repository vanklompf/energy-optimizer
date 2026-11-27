"""Native PV export: a temporary charge ceiling, not a battery-power command."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

from .battery_diagnostics import limit_entities, power_snapshot
from .battery_reserve import reserve_observation
from .capabilities import EffectiveCapabilities
from .config import Settings
from .ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    HaState,
)

_POWER_ENTITIES = (
    ENTITY_BATTERY_POWER, ENTITY_CONSUMED_POWER, ENTITY_GRID_IMPORT_POWER,
    ENTITY_GRID_EXPORT_POWER, ENTITY_PV_POWER,
)

# Two displayed SoC steps; independent of the cutoff-register readback tolerance.
CHARGE_CEILING_MARGIN_PCT = 0.2


@dataclass
class CeilingSettling:
    """Bounded entry-window integration, not metered energy or a safety predicate."""

    requested_at: dt.datetime
    initial_soc_pct: float
    last_point: tuple[dt.datetime, float] | None = None
    sampled_charge_kwh: float = 0.0
    covered_seconds: float = 0.0
    distinct_reports: int = 0
    skipped_gaps: int = 0

    def observe(self, states: dict[str, HaState | None], settings: Settings,
                now: dt.datetime) -> dict[str, object]:
        state = states.get(ENTITY_BATTERY_POWER)
        source = (state.last_reported or state.last_updated) if state else None
        power = state.as_float() if state else None
        if (source is not None and self.requested_at < source <= now
                and (now - source).total_seconds()
                <= settings.battery_control_max_telemetry_age_seconds
                and power is not None and math.isfinite(power)
                and (self.last_point is None or source > self.last_point[0])):
            if self.last_point is not None:
                seconds = (source - self.last_point[0]).total_seconds()
                if seconds <= settings.battery_control_max_telemetry_age_seconds:
                    self.sampled_charge_kwh += (
                        max(0.0, power) + max(0.0, self.last_point[1])
                    ) / 2 * seconds / 3600
                    self.covered_seconds += seconds
                else:
                    self.skipped_gaps += 1
            self.last_point = (source, power)
            self.distinct_reports += 1
        capacity = settings.battery_capacity_kwh
        return {
            "initial_soc_pct": self.initial_soc_pct,
            "sampled_charge_kwh": self.sampled_charge_kwh,
            "covered_seconds": self.covered_seconds,
            "distinct_battery_reports": self.distinct_reports,
            "skipped_gaps": self.skipped_gaps,
            "configured_soc_step_energy_kwh": capacity * 0.001 if capacity else None,
        }


def power_report_at(states: dict[str, HaState | None]) -> dt.datetime | None:
    """Latest plant power report; native battery power can remain pinned at zero."""
    sources = [source for entity in _POWER_ENTITIES
               if (state := states.get(entity)) is not None
               and (source := state.last_reported or state.last_updated) is not None]
    return max(sources, default=None)


def charge_ceiling_pct(soc: float, settings: Settings) -> float:
    """40047 uses 0.1% resolution, even if HA advertises a finer number step."""
    if not math.isfinite(soc) or not 0 <= soc <= 100:
        raise ValueError("pv_export_soc_invalid")
    _, _, normal_ceiling, floor = settings.local_restore_values()
    if soc < floor:
        raise ValueError("pv_export_soc_below_local_reserve")
    return min(normal_ceiling, math.floor(soc * 10 + 1e-8) / 10)


def observation_entities(settings: Settings) -> list[str]:
    return [
        ENTITY_BATTERY_POWER, ENTITY_CONSUMED_POWER, ENTITY_GRID_IMPORT_POWER,
        ENTITY_GRID_EXPORT_POWER, ENTITY_PV_POWER, ENTITY_SOC, ENTITY_EMS_MODE,
        settings.battery_control_remote_ems_switch_entity,
        settings.battery_control_mode_select_entity,
        *limit_entities(settings),
        *([settings.battery_control_backup_soc_entity]
          if settings.battery_control_backup_soc_entity else []),
    ]


def observe(
    states: dict[str, HaState | None], *, settings: Settings,
    capabilities: EffectiveCapabilities, cutoff: float, now: dt.datetime,
    requested_at: dt.datetime | None = None,
) -> tuple[str | None, dict[str, object]]:
    """Evidence shared by entry and monitoring. Zero/small export is normal.

    Native MSC may discharge to loads or recharge below the frozen ceiling.
    Ineffective selling is diagnostic; only charging beyond the SoC allowance
    rejects on economic behavior. Independent safety/configuration checks remain.
    """
    fields = {
        "battery_power_kw": ENTITY_BATTERY_POWER, "load_kw": ENTITY_CONSUMED_POWER,
        "grid_import_kw": ENTITY_GRID_IMPORT_POWER, "grid_export_kw": ENTITY_GRID_EXPORT_POWER,
        "pv_power_kw": ENTITY_PV_POWER, "soc_pct": ENTITY_SOC,
        "charge_cutoff_pct": settings.battery_control_charge_cutoff_entity,
    }
    values = {name: state.as_float() if (state := states.get(entity)) else None
              for name, entity in fields.items()}
    report_at = power_report_at(states)
    feed_fresh = report_at is not None and 0 <= (now - report_at).total_seconds() <= (
        settings.battery_control_max_telemetry_age_seconds
    )
    evidence: dict[str, object] = {
        "sampled_at": now.isoformat(), "cutoff_soc_pct": cutoff, **values,
        "snapshot": power_snapshot(states, settings, now),
        "verification_elapsed_seconds": (now - requested_at).total_seconds()
        if requested_at else None,
        "power_report_at": report_at.isoformat() if report_at else None,
        "source_times": {
            entity: source.isoformat()
            if state and (source := state.last_reported or state.last_updated) else None
            for entity, state in states.items()
        },
    }
    if settings.battery_control_backup_soc_entity:
        reserve = reserve_observation(
            states.get(settings.battery_control_backup_soc_entity), settings, now,
        )
        evidence["backup_soc"] = reserve
        if not reserve["verified"]:
            return str(reserve["reason"]), evidence
    numbers: dict[str, float] = {}
    for name, entity in fields.items():
        value = values[name]
        state = states.get(entity)
        if value is None or not math.isfinite(value) or (name != "battery_power_kw" and value < 0):
            return "pv_export_telemetry_invalid", evidence
        numbers[name] = value
        source_at = (state.last_reported or state.last_updated) if state else None
        if source_at is None or source_at > now:
            return "pv_export_telemetry_stale", evidence
        # Sigen/HA suppresses unchanged SoC, settings and zero-valued sensors.
        # Their old change timestamps do not mean the current value is stale.
        # Require a live power feed and keep nonzero power age strictly bounded.
        if name not in {"soc_pct", "charge_cutoff_pct"} and value != 0 and (
            now - source_at
        ).total_seconds() > settings.battery_control_max_telemetry_age_seconds:
            return "pv_export_telemetry_stale", evidence
    if not feed_fresh:
        return "pv_export_telemetry_stale", evidence
    if requested_at and (report_at is None or report_at <= requested_at):
        return "pv_export_awaiting_post_write_power", evidence
    remote = states.get(settings.battery_control_remote_ems_switch_entity)
    mode = states.get(ENTITY_EMS_MODE)
    command = states.get(settings.battery_control_mode_select_entity)
    evidence.update(remote_ems_switch=remote.state if remote else None,
                    ems_mode=mode.state if mode else None,
                    command_mode=command.state if command else None)
    if (remote is None or remote.state != "off" or mode is None
            or mode.state != "Maximum Self Consumption"
            or command is None or command.state != "Standby"):
        return "pv_export_local_mode_changed", evidence
    battery = numbers["battery_power_kw"]
    load = numbers["load_kw"]
    pv = numbers["pv_power_kw"]
    soc = numbers["soc_pct"]
    grid_in = numbers["grid_import_kw"]
    grid_out = numbers["grid_export_kw"]
    ceiling = numbers["charge_cutoff_pct"]
    evidence["ceiling_diagnostics"] = {
        "soc_minus_cutoff_pct": soc - cutoff,
        "register_resolution_pct": 0.1,
        "comparison_tolerance_pct": 0.05,
        "charge_ceiling_margin_pct": CHARGE_CEILING_MARGIN_PCT,
        "charging_at_displayed_ceiling": battery > settings.battery_control_deadband_kw
        and soc >= cutoff - 0.05,
    }
    if not 0 <= soc <= 100 or abs(ceiling - cutoff) > 0.05:
        return "pv_export_charge_ceiling_changed", evidence
    if (grid_in > capabilities.grid_import_limit_kw
            or grid_out > capabilities.grid_export_limit_kw):
        return "pv_export_site_limit_exceeded", evidence
    band = settings.battery_control_deadband_kw
    if battery > band and soc > cutoff + CHARGE_CEILING_MARGIN_PCT + 1e-9:
        return "pv_export_charge_ceiling_not_enforced", evidence
    warnings = []
    if battery > band and soc >= cutoff - 0.05:
        warnings.append("pv_export_charging_at_ceiling")
    if grid_out > band and -battery * settings.eta_discharge > max(0.0, load - pv) + band:
        warnings.append("pv_export_unexpected_battery_export")
    if pv <= load and grid_out <= band:
        warnings.append("pv_export_no_surplus")
    evidence["warnings"] = warnings
    evidence["behavior"] = (
        "recharging_to_ceiling" if battery > band else "serving_house_load" if battery < -band
        else "surplus_export_observed" if grid_out > band else "no_surplus"
    )
    return None, evidence
