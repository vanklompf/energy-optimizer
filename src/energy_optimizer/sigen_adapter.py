"""Explicit Sigen Home Assistant adapter for telemetry and rating discovery."""

from __future__ import annotations

import datetime as dt
import math

from .capabilities import CapabilityEvidence, EquipmentCapabilities
from .ha_client import (
    ENTITY_RATED_CAPACITY,
    ENTITY_RATED_CHARGE,
    ENTITY_RATED_DISCHARGE,
    HaClient,
    HaState,
    TelemetrySnapshot,
)


class SigenHaAdapter:
    def __init__(
        self,
        ha: HaClient,
        *,
        mode_select_entity: str,
        required_modes: frozenset[str],
        rated_capacity_entity: str = ENTITY_RATED_CAPACITY,
        rated_charge_entity: str = ENTITY_RATED_CHARGE,
        rated_discharge_entity: str = ENTITY_RATED_DISCHARGE,
    ) -> None:
        self._ha = ha
        self._mode_select_entity = mode_select_entity
        self._required_modes = required_modes
        self._rated_capacity_entity = rated_capacity_entity
        self._rated_charge_entity = rated_charge_entity
        self._rated_discharge_entity = rated_discharge_entity

    async def read_telemetry(self) -> TelemetrySnapshot:
        return await self._ha.snapshot()

    async def discover_capabilities(self) -> EquipmentCapabilities:
        observed_at = dt.datetime.now(tz=dt.UTC)
        states = await self._ha.get_states(
            [
                self._rated_capacity_entity,
                self._rated_charge_entity,
                self._rated_discharge_entity,
                self._mode_select_entity,
            ]
        )
        evidence = {
            "battery_capacity_kwh": _rating_evidence(
                states.get(self._rated_capacity_entity), self._rated_capacity_entity, "kWh"
            ),
            "battery_max_charge_kw": _rating_evidence(
                states.get(self._rated_charge_entity), self._rated_charge_entity, "kW"
            ),
            "battery_max_discharge_kw": _rating_evidence(
                states.get(self._rated_discharge_entity), self._rated_discharge_entity, "kW"
            ),
        }
        mode_state = states.get(self._mode_select_entity)
        options = mode_state.attributes.get("options") if mode_state is not None else None
        modes = (
            frozenset(str(item) for item in options)
            if isinstance(options, list)
            else frozenset()
        )
        errors = [
            f"{name}:{item.reason}" for name, item in evidence.items() if not item.valid
        ]
        missing_modes = sorted(self._required_modes - modes)
        if missing_modes:
            errors.append(f"required_control_modes_missing:{','.join(missing_modes)}")
        return EquipmentCapabilities(
            battery_capacity_kwh=evidence["battery_capacity_kwh"].value,
            battery_max_charge_kw=evidence["battery_max_charge_kw"].value,
            battery_max_discharge_kw=evidence["battery_max_discharge_kw"].value,
            inverter_ac_limit_kw=None,
            supported_control_modes=modes,
            source="sigen_home_assistant",
            observed_at=observed_at,
            evidence=evidence,
            valid=not errors,
            validation_errors=tuple(errors),
        )


def _rating_evidence(
    state: HaState | None, entity_id: str, expected_unit: str
) -> CapabilityEvidence:
    if state is None:
        return CapabilityEvidence(entity_id, None, None, None, False, "missing")
    unit_value = state.attributes.get("unit_of_measurement")
    unit = str(unit_value) if unit_value is not None else None
    value = state.as_float()
    if value is None:
        return CapabilityEvidence(entity_id, state.state, None, unit, False, "unavailable")
    if not math.isfinite(value) or value <= 0:
        return CapabilityEvidence(entity_id, state.state, value, unit, False, "not_positive_finite")
    if unit != expected_unit:
        return CapabilityEvidence(entity_id, state.state, value, unit, False, "unexpected_unit")
    return CapabilityEvidence(entity_id, state.state, value, unit, True)
