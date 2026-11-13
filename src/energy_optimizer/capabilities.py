"""Vendor-neutral equipment discovery and effective site capability resolution."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from typing import Protocol

from .ha_client import TelemetrySnapshot


@dataclass(frozen=True, slots=True)
class CapabilityEvidence:
    entity_id: str
    raw_value: str | None
    value: float | None
    unit: str | None
    valid: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class EquipmentCapabilities:
    battery_capacity_kwh: float | None
    battery_max_charge_kw: float | None
    battery_max_discharge_kw: float | None
    inverter_ac_limit_kw: float | None
    supported_control_modes: frozenset[str]
    source: str
    observed_at: dt.datetime
    evidence: dict[str, CapabilityEvidence]
    valid: bool
    validation_errors: tuple[str, ...] = ()

    @property
    def fingerprint(self) -> str | None:
        if not self.valid:
            return None
        payload = {
            "battery_capacity_kwh": self.battery_capacity_kwh,
            "battery_max_charge_kw": self.battery_max_charge_kw,
            "battery_max_discharge_kw": self.battery_max_discharge_kw,
            "inverter_ac_limit_kw": self.inverter_ac_limit_kw,
            "supported_control_modes": sorted(self.supported_control_modes),
            "source": self.source,
            "sources": {
                name: item.entity_id for name, item in sorted(self.evidence.items())
            },
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    def as_dict(self) -> dict[str, object]:
        return {
            "battery_capacity_kwh": self.battery_capacity_kwh,
            "battery_max_charge_kw": self.battery_max_charge_kw,
            "battery_max_discharge_kw": self.battery_max_discharge_kw,
            "inverter_ac_limit_kw": self.inverter_ac_limit_kw,
            "supported_control_modes": sorted(self.supported_control_modes),
            "source": self.source,
            "observed_at": self.observed_at.isoformat(),
            "evidence": {name: asdict(item) for name, item in self.evidence.items()},
            "valid": self.valid,
            "validation_errors": list(self.validation_errors),
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> EquipmentCapabilities:
        evidence_data = data.get("evidence")
        evidence = {
            str(name): CapabilityEvidence(**item)
            for name, item in (evidence_data.items() if isinstance(evidence_data, dict) else [])
            if isinstance(item, dict)
        }
        observed = dt.datetime.fromisoformat(str(data["observed_at"]))
        return cls(
            battery_capacity_kwh=_optional_float(data.get("battery_capacity_kwh")),
            battery_max_charge_kw=_optional_float(data.get("battery_max_charge_kw")),
            battery_max_discharge_kw=_optional_float(data.get("battery_max_discharge_kw")),
            inverter_ac_limit_kw=_optional_float(data.get("inverter_ac_limit_kw")),
            supported_control_modes=frozenset(_string_items(data.get("supported_control_modes"))),
            source=str(data.get("source", "unknown")),
            observed_at=observed,
            evidence=evidence,
            valid=bool(data.get("valid")),
            validation_errors=tuple(_string_items(data.get("validation_errors"))),
        )


@dataclass(frozen=True, slots=True)
class EffectiveCapabilities:
    battery_capacity_kwh: float
    battery_max_charge_kw: float
    battery_max_discharge_kw: float
    inverter_ac_limit_kw: float
    site_import_limit_kw: float
    site_export_limit_kw: float
    export_operating_margin_pct: float = 0.0

    @property
    def export_operating_limit_kw(self) -> float:
        """Meter-side command/planning target, never the hard trip threshold."""
        return self.site_export_limit_kw * (1.0 - self.export_operating_margin_pct / 100.0)

    @property
    def grid_import_limit_kw(self) -> float:
        return self.site_import_limit_kw

    @property
    def grid_export_limit_kw(self) -> float:
        return self.site_export_limit_kw

    def as_dict(self) -> dict[str, float]:
        return {
            **asdict(self),
            "grid_import_limit_kw": self.grid_import_limit_kw,
            "grid_export_limit_kw": self.grid_export_limit_kw,
            "export_operating_limit_kw": self.export_operating_limit_kw,
        }


@dataclass(frozen=True, slots=True)
class CapabilityResolution:
    effective: EffectiveCapabilities | None
    errors: tuple[str, ...]


class EnergySystemAdapter(Protocol):
    async def read_telemetry(self) -> TelemetrySnapshot: ...

    async def discover_capabilities(self) -> EquipmentCapabilities: ...


def resolve_capabilities(
    discovered: EquipmentCapabilities | None,
    *,
    battery_capacity_kwh: float | None,
    battery_max_charge_kw: float | None,
    battery_max_discharge_kw: float | None,
    inverter_ac_limit_kw: float | None,
    site_import_limit_kw: float | None,
    site_export_limit_kw: float | None,
    export_operating_margin_pct: float = 0.0,
) -> CapabilityResolution:
    """Apply each configured value as discovery ceiling or standalone fallback."""

    def rating(name: str, detected: float | None, configured: float | None) -> float | None:
        values: list[float] = []
        for value in (detected, configured):
            if _positive(value):
                assert value is not None
                values.append(value)
        if not values:
            errors.append(f"{name}_unresolved")
            return None
        return min(values)

    errors: list[str] = []
    if not math.isfinite(export_operating_margin_pct) or not 0 <= export_operating_margin_pct < 100:
        errors.append("export_operating_margin_invalid")
    usable = discovered if discovered is not None and discovered.valid else None
    capacity = rating(
        "battery_capacity",
        usable.battery_capacity_kwh if usable else None,
        battery_capacity_kwh,
    )
    charge = rating(
        "battery_max_charge",
        usable.battery_max_charge_kw if usable else None,
        battery_max_charge_kw,
    )
    discharge = rating(
        "battery_max_discharge",
        usable.battery_max_discharge_kw if usable else None,
        battery_max_discharge_kw,
    )
    inverter = rating(
        "inverter_ac_limit",
        usable.inverter_ac_limit_kw if usable else None,
        inverter_ac_limit_kw,
    )
    if not _positive(site_import_limit_kw):
        errors.append("site_import_limit_unresolved")
    if not _positive(site_export_limit_kw):
        errors.append("site_export_limit_unresolved")
    if errors:
        return CapabilityResolution(None, tuple(errors))
    assert capacity is not None and charge is not None and discharge is not None
    assert inverter is not None and site_import_limit_kw is not None
    assert site_export_limit_kw is not None
    return CapabilityResolution(
        EffectiveCapabilities(
            battery_capacity_kwh=capacity,
            battery_max_charge_kw=charge,
            battery_max_discharge_kw=discharge,
            inverter_ac_limit_kw=inverter,
            site_import_limit_kw=site_import_limit_kw,
            site_export_limit_kw=site_export_limit_kw,
            export_operating_margin_pct=export_operating_margin_pct,
        ),
        (),
    )


def charge_command_limit_kw(
    requested_kw: float,
    capabilities: EffectiveCapabilities,
    *,
    house_demand_kw: float,
    pv_power_kw: float,
    eta_charge: float,
) -> float:
    """Bound battery-side charge by independent hybrid AC and whole-site limits."""
    return quantize_power_kw(max(
        0.0,
        min(
            requested_kw,
            capabilities.battery_max_charge_kw,
            # No independently verified instantaneous grid-point clamp exists.
            # Reserve for complete PV loss, on both bridge and site, before issuing.
            capabilities.inverter_ac_limit_kw * eta_charge,
            (capabilities.site_import_limit_kw - house_demand_kw) * eta_charge,
        ),
    ))


def export_command_limit_kw(
    requested_kw: float,
    capabilities: EffectiveCapabilities,
    *,
    house_demand_kw: float,
    pv_power_kw: float,
    eta_discharge: float,
    meter_limit_kw: float,
) -> float:
    """Bound shared PV/battery AC output separately from whole-site export."""
    headroom_kw = (
        min(capabilities.export_operating_limit_kw, meter_limit_kw) + house_demand_kw - pv_power_kw
    )
    return quantize_power_kw(max(
        0.0,
        min(
            requested_kw,
            capabilities.battery_max_discharge_kw,
            (capabilities.inverter_ac_limit_kw - pv_power_kw) / eta_discharge,
            headroom_kw / eta_discharge,
        ),
    ))


def quantize_power_kw(power_kw: float) -> float:
    """Sigen power registers resolve 1 W; never round above an admitted bound."""
    # Ignore sub-nanowatt float noise so quantization remains idempotent.
    return math.floor(max(0.0, power_kw) * 1000 + 1e-9) / 1000


def _positive(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float, str)):
        raise TypeError("capability value is not numeric")
    return float(value)


def _string_items(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]
