from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest

from energy_optimizer.capabilities import (
    EffectiveCapabilities,
    EquipmentCapabilities,
    charge_command_limit_kw,
    export_command_limit_kw,
    quantize_power_kw,
    resolve_capabilities,
)
from energy_optimizer.config import Settings
from energy_optimizer.ha_client import (
    ENTITY_RATED_CAPACITY,
    ENTITY_RATED_CHARGE,
    ENTITY_RATED_DISCHARGE,
    TelemetrySnapshot,
)
from energy_optimizer.service import Service
from energy_optimizer.sigen_adapter import SigenHaAdapter
from energy_optimizer.store import Store
from ha_emulator import EmulatedHa, ha_state

MODE_ENTITY = "select.sigen_plant_remote_ems_control_mode"
REQUIRED_MODES = frozenset(
    {
        "Standby",
        "Command Charging (Grid First)",
        "Command Discharging (PV First)",
        "Command Discharging (ESS First)",
    }
)


def _equipment(*, charge_kw: float = 8.8) -> EquipmentCapabilities:
    return EquipmentCapabilities(
        battery_capacity_kwh=18.08,
        battery_max_charge_kw=charge_kw,
        battery_max_discharge_kw=9.6,
        inverter_ac_limit_kw=None,
        supported_control_modes=REQUIRED_MODES,
        source="test",
        observed_at=dt.datetime(2026, 8, 31, tzinfo=dt.UTC),
        evidence={},
        valid=True,
    )


def _settings(db: str = ":memory:") -> Settings:
    return Settings(
        db=db,
        mqtt_enabled=False,
        battery_capacity_kwh=18.08,
        battery_max_charge_kw=8.8,
        battery_max_discharge_kw=9.6,
        site_import_limit_kw=11.0,
        site_export_limit_kw=6.6,
        inverter_limit_kw=6.0,
    )


def test_configured_rating_is_ceiling_and_fallback() -> None:
    discovered = resolve_capabilities(
        _equipment(charge_kw=9.2),
        battery_capacity_kwh=18.08,
        battery_max_charge_kw=8.8,
        battery_max_discharge_kw=9.6,
        inverter_ac_limit_kw=6.0,
        site_import_limit_kw=11.0,
        site_export_limit_kw=6.6,
    )
    fallback = resolve_capabilities(
        None,
        battery_capacity_kwh=18.08,
        battery_max_charge_kw=8.8,
        battery_max_discharge_kw=9.6,
        inverter_ac_limit_kw=6.0,
        site_import_limit_kw=11.0,
        site_export_limit_kw=6.6,
    )

    assert discovered.effective is not None
    assert discovered.effective.battery_max_charge_kw == 8.8
    assert discovered.effective.grid_import_limit_kw == 11.0
    assert discovered.effective.grid_export_limit_kw == 6.6
    assert fallback.effective == discovered.effective


def test_charge_command_keeps_house_demand_outside_inverter_headroom() -> None:
    resolution = resolve_capabilities(
        None,
        battery_capacity_kwh=18.08,
        battery_max_charge_kw=8.8,
        battery_max_discharge_kw=9.6,
        inverter_ac_limit_kw=6.0,
        site_import_limit_kw=11.0,
        site_export_limit_kw=6.6,
    )
    assert resolution.effective is not None

    assert charge_command_limit_kw(
        8.8,
        resolution.effective,
        house_demand_kw=1.4,
        pv_power_kw=0.4,
        eta_charge=0.9,
    ) == pytest.approx(5.4)


@pytest.mark.parametrize("pv_kw", [0.0, 0.5, 3.0])
@pytest.mark.parametrize("load_kw", [0.3, 10.0, 14.0])
def test_pv_first_rollout_ceiling_reserves_complete_solar_loss(pv_kw, load_kw) -> None:
    eta = 0.9 ** 0.5
    resolution = resolve_capabilities(
        _equipment(), battery_capacity_kwh=None, battery_max_charge_kw=4.5,
        battery_max_discharge_kw=None, inverter_ac_limit_kw=6.6,
        site_import_limit_kw=14.0, site_export_limit_kw=5.5,
    )
    assert resolution.effective is not None
    assert resolution.effective.battery_max_charge_kw == 4.5
    command = charge_command_limit_kw(
        8.8, resolution.effective, house_demand_kw=load_kw,
        pv_power_kw=pv_kw, eta_charge=eta,
    )
    assert command <= 4.5
    assert command / eta < 4.744
    assert command / eta + load_kw <= 14.0


@pytest.mark.parametrize("pv_kw", [0, 0.01, 0.011, 2])
def test_pv_does_not_reduce_normal_charge_ceiling(pv_kw):
    caps = EffectiveCapabilities(18.08, 8.8, 9.6, 6.6, 14, 5.5)
    assert charge_command_limit_kw(
        8.8, caps, house_demand_kw=0.3, pv_power_kw=pv_kw,
        eta_charge=0.9 ** 0.5,
    ) == pytest.approx(6.261)
    # Solar does not waive headroom reserved for complete loss of PV.
    assert charge_command_limit_kw(
        8.8, caps, house_demand_kw=13, pv_power_kw=pv_kw,
        eta_charge=0.9 ** 0.5,
    ) <= 0.9 ** 0.5


@pytest.mark.parametrize("pv_kw,load_kw,expected", [
    (5.349, 0.225, 0.723),
    (6.5, 0.225, 0.0),
    (0.0, 3.0, 6.666),
])
def test_export_command_uses_battery_side_headroom(pv_kw, load_kw, expected) -> None:
    store = Store(":memory:")
    store.create_all()
    service = Service(_settings(), store)
    assert export_command_limit_kw(
        9.6, service.effective_capabilities, house_demand_kw=load_kw,
        pv_power_kw=pv_kw, eta_discharge=0.9, meter_limit_kw=6.6,
    ) == pytest.approx(expected)


@pytest.mark.parametrize("house,pv,expected", [
    (5.0, 0.0, 5.94),  # House plus AC charging exceeds 6.6, not the 14 kW site cap.
    (12.0, 0.0, 1.8),
    (12.0, 1.0, 1.8),
    (1.0, 4.0, 5.94),  # Reserve headroom for instantaneous total PV loss.
    (15.0, 0.0, 0.0),
])
def test_charge_independent_site_and_hybrid_bounds(house, pv, expected) -> None:
    capabilities = EffectiveCapabilities(18.08, 8.8, 9.6, 6.6, 14.0, 6.6)
    assert capabilities.grid_import_limit_kw == 14.0
    assert capabilities.grid_export_limit_kw == 6.6
    assert charge_command_limit_kw(
        10.0, capabilities, house_demand_kw=house, pv_power_kw=pv, eta_charge=0.9,
    ) == pytest.approx(expected)


@pytest.mark.parametrize("house,pv,meter,expected", [
    (3.0, 5.6, 6.6, 1.111),
    (3.0, 6.6, 6.6, 0.0),
    (0.5, 2.0, 3.0, 1.666),
    (3.0, 0.0, 3.0, 6.666),
    (0.0, 4.0, 3.0, 0.0),
])
def test_export_independent_site_and_hybrid_bounds(house, pv, meter, expected) -> None:
    capabilities = EffectiveCapabilities(18.08, 8.8, 9.6, 6.6, 14.0, 6.6)
    assert export_command_limit_kw(
        10.0, capabilities, house_demand_kw=house, pv_power_kw=pv,
        eta_discharge=0.9, meter_limit_kw=meter,
    ) == pytest.approx(expected)


@pytest.mark.asyncio
async def test_sigen_discovery_validates_dedicated_ratings_without_writes() -> None:
    ha = EmulatedHa(
        states={
            ENTITY_RATED_CAPACITY: ha_state(
                ENTITY_RATED_CAPACITY, "18.08", attributes={"unit_of_measurement": "kWh"}
            ),
            ENTITY_RATED_CHARGE: ha_state(
                ENTITY_RATED_CHARGE, "8.8", attributes={"unit_of_measurement": "kW"}
            ),
            ENTITY_RATED_DISCHARGE: ha_state(
                ENTITY_RATED_DISCHARGE, "9.6", attributes={"unit_of_measurement": "kW"}
            ),
            MODE_ENTITY: ha_state(
                MODE_ENTITY, "Standby", attributes={"options": sorted(REQUIRED_MODES)}
            ),
        }
    )

    result = await SigenHaAdapter(
        ha,  # type: ignore[arg-type]
        mode_select_entity=MODE_ENTITY,
        required_modes=REQUIRED_MODES,
    ).discover_capabilities()

    assert result.valid is True
    assert result.battery_capacity_kwh == 18.08
    assert result.fingerprint is not None
    assert ha.calls == []


@pytest.mark.parametrize("power,expected", [(0.120000562, 0.12), (1.001, 1.001), (5.94, 5.94)])
def test_power_quantization_rounds_down_and_is_idempotent(power, expected):
    assert quantize_power_kw(power) == expected
    assert quantize_power_kw(quantize_power_kw(power)) == expected


@pytest.mark.asyncio
async def test_sigen_discovery_rejects_wrong_unit_and_nonfinite_value() -> None:
    ha = EmulatedHa(
        states={
            ENTITY_RATED_CAPACITY: ha_state(
                ENTITY_RATED_CAPACITY, "18.08", attributes={"unit_of_measurement": "kW"}
            ),
            ENTITY_RATED_CHARGE: ha_state(
                ENTITY_RATED_CHARGE, "nan", attributes={"unit_of_measurement": "kW"}
            ),
            ENTITY_RATED_DISCHARGE: ha_state(
                ENTITY_RATED_DISCHARGE, "9.6", attributes={"unit_of_measurement": "kW"}
            ),
            MODE_ENTITY: ha_state(
                MODE_ENTITY, "Standby", attributes={"options": sorted(REQUIRED_MODES)}
            ),
        }
    )

    result = await SigenHaAdapter(
        ha,  # type: ignore[arg-type]
        mode_select_entity=MODE_ENTITY,
        required_modes=REQUIRED_MODES,
    ).discover_capabilities()

    assert result.valid is False
    assert "unexpected_unit" in ";".join(result.validation_errors)
    assert "not_positive_finite" in ";".join(result.validation_errors)


def test_accepted_snapshot_is_cache_and_valid_change_is_drift(tmp_path) -> None:
    db = str(tmp_path / "capabilities.sqlite")
    store = Store(db)
    store.create_all()
    first = Service(_settings(db), store)
    first._accept_capabilities(_equipment())

    restarted = Service(_settings(db), store)
    assert restarted.accepted_capabilities is not None
    assert restarted.effective_capabilities.battery_max_charge_kw == 8.8

    restarted.discovered_capabilities = _equipment(charge_kw=8.0)
    restarted.capability_drift = (
        restarted.discovered_capabilities.fingerprint
        != restarted.accepted_capabilities.fingerprint
    )
    restarted._capability_resolution = restarted._resolve_capabilities(
        restarted.accepted_capabilities
    )

    assert restarted.capability_control_blockers == ["capability_drift"]
    assert restarted.effective_capabilities.battery_max_charge_kw == 8.8


async def test_failed_discovery_retries_after_fresh_collection_and_retains_drift(monkeypatch):
    store = Store(":memory:")
    store.create_all()
    service = Service(_settings().model_copy(update={"ha_token": "dummy"}), store)
    now = dt.datetime(2026, 9, 26, 12, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    snapshot = TelemetrySnapshot(now, 50, 0, 0, 0, 1, 1, 0, "Maximum Self Consumption", False, [])
    results = [ConnectionError("offline"), _equipment(), _equipment(charge_kw=8.0),
               replace(_equipment(), valid=False, validation_errors=("unavailable",)),
               ConnectionError("offline"), _equipment()]
    calls = []

    class Ha:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def snapshot(self): return snapshot

    class Adapter:
        def __init__(self, *args, **kwargs): pass
        async def discover_capabilities(self):
            calls.append(True)
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

    async def watchdog(*args): return True, "ok"

    monkeypatch.setattr("energy_optimizer.service.HaClient", Ha)
    monkeypatch.setattr("energy_optimizer.service.SigenHaAdapter", Adapter)
    monkeypatch.setattr(service, "_watchdog_health", watchdog)
    assert (await service.reconcile_capabilities())["state"] == "fallback"
    snapshot.stale = True
    await service.collect_telemetry()
    assert len(calls) == 1
    snapshot.stale = False
    snapshot.ts = now - dt.timedelta(seconds=121)
    await service.collect_telemetry()
    assert len(calls) == 1
    snapshot.ts = now
    await service.collect_telemetry()
    assert len(calls) == 2
    assert service.capability_status()["state"] == "ok"
    assert service.capability_discovery_error is None
    assert service.capability_status()["last_discovery_error"] is not None
    accepted = service.accepted_capabilities.fingerprint
    await service.collect_telemetry()
    assert len(calls) == 2  # Healthy collection does not poll ratings needlessly.
    assert (await service.reconcile_capabilities())["state"] == "drift"
    assert (await service.reconcile_capabilities())["state"] == "drift"  # Invalid is not recovery.
    await service.collect_telemetry()  # An outage also cannot clear real drift.
    assert service.capability_control_blockers == ["capability_drift"]
    assert service.accepted_capabilities.fingerprint == accepted
    await service.collect_telemetry()
    assert service.capability_status()["state"] == "ok"
    assert service.capability_control_blockers == []
