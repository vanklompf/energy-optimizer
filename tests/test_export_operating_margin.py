"""Non-actuating regression tests for the site export operating target."""
from dataclasses import replace

import pytest

from energy_optimizer.capabilities import EffectiveCapabilities, export_command_limit_kw
from energy_optimizer.config import Settings
from energy_optimizer.service import Service
from energy_optimizer.sigenergy_control import _configured_capabilities
from energy_optimizer.store import Store


def test_configured_margin_reaches_planner_and_standalone_controller():
    settings = Settings(
        db=":memory:", mqtt_enabled=False, battery_capacity_kwh=18.08,
        battery_max_charge_kw=8.8, battery_max_discharge_kw=9.6,
        inverter_limit_kw=6.6, site_import_limit_kw=14, site_export_limit_kw=4,
        export_operating_margin_pct=3,
    )
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    assert service.effective_capabilities.export_operating_limit_kw == pytest.approx(3.88)
    assert service.optimiser_params().site_export_limit_kw == pytest.approx(3.88)
    status = service.capability_status()
    assert status["configured"]["export_operating_margin_pct"] == 3
    assert status["effective"]["export_operating_limit_kw"] == pytest.approx(3.88)
    assert _configured_capabilities(settings).export_operating_limit_kw == pytest.approx(3.88)


@pytest.mark.parametrize("value", [-1, 100, float("nan"), float("inf")])
def test_invalid_margin_rejected(value):
    with pytest.raises(ValueError):
        Settings(export_operating_margin_pct=value)


def test_export_margin_reserves_meter_headroom_without_moving_hard_guard():
    caps = EffectiveCapabilities(18.08, 8.8, 9.6, 6.6, 14.0, 4.0)
    caps = replace(caps, export_operating_margin_pct=3.0)
    assert caps.grid_export_limit_kw == 4.0
    assert caps.export_operating_limit_kw == pytest.approx(3.88)
    assert caps.as_dict()["export_operating_limit_kw"] == pytest.approx(3.88)
    assert export_command_limit_kw(
        9.6, caps, house_demand_kw=0.2, pv_power_kw=1.0,
        eta_discharge=0.9, meter_limit_kw=4.0,
    ) == 3.422  # Round down to the executable 1-W register step.
    # An already-margined intent is not margined a second time.
    assert export_command_limit_kw(
        9.6, caps, house_demand_kw=0.2, pv_power_kw=1.0,
        eta_discharge=0.9, meter_limit_kw=3.88,
    ) == 3.422
