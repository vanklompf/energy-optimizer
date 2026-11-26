"""Offline charging-contract gates; no physical equipment calls."""

import datetime as dt

import pytest

from energy_optimizer.config import Settings


def test_pv_first_defaults_unverified():
    s = Settings(_env_file=None)
    assert s.battery_control_charge_strategy == "legacy_grid_first"
    assert s.battery_control_pv_first_verified is False
    assert s.battery_control_pv_first_night_verified is False


def test_legacy_requires_independent_darkness_even_with_zero_pv():
    from energy_optimizer.charge_strategy import charge_strategy_blocker

    s = Settings(_env_file=None)
    noon = dt.datetime(2026, 9, 26, 10, tzinfo=dt.UTC)
    night = noon.replace(hour=22)
    assert (
        charge_strategy_blocker(s, noon, pv_kw=0, requested_kw=2) == "solar_possible_legacy_blocked"
    )
    assert charge_strategy_blocker(s, night, pv_kw=0, requested_kw=2) is None
    assert (
        charge_strategy_blocker(s, night, pv_kw=0.5, requested_kw=2)
        == "solar_possible_legacy_blocked"
    )


def test_pv_first_gate_and_safe_region():
    from energy_optimizer.charge_strategy import charge_strategy_blocker

    noon = dt.datetime(2026, 9, 26, 10, tzinfo=dt.UTC)
    s = Settings(_env_file=None, battery_control_charge_strategy="pv_first")
    assert charge_strategy_blocker(s, noon, pv_kw=1, requested_kw=2) == "pv_first_unverified"
    s.battery_control_pv_first_verified = True
    assert charge_strategy_blocker(s, noon, pv_kw=1, requested_kw=2) is None
    assert charge_strategy_blocker(s, noon, pv_kw=0, requested_kw=2) == "pv_first_night_unverified"
    assert (
        charge_strategy_blocker(s, noon, pv_kw=4, requested_kw=2)
        == "pv_first_outside_verified_region"
    )
    assert (
        charge_strategy_blocker(s, noon.replace(hour=22), pv_kw=0, requested_kw=2)
        == "pv_first_night_unverified"
    )


def test_live_headroom_survives_total_pv_loss():
    from energy_optimizer.capabilities import EffectiveCapabilities, charge_command_limit_kw

    caps = EffectiveCapabilities(10, 8, 8, 6, 7, 6)
    result = charge_command_limit_kw(8, caps, house_demand_kw=4, pv_power_kw=5, eta_charge=0.9)
    assert result <= 2.7


def test_charge_source_consistency_and_native_solar_exit():
    from energy_optimizer.charge_strategy import charge_observation_reason

    s = Settings(
        _env_file=None,
        battery_control_charge_strategy="pv_first",
        battery_control_pv_first_verified=True,
    )
    common = dict(
        settings=s, requested_kw=2, battery_kw=2, load_kw=1, grid_export_kw=0, site_limit_kw=7
    )
    # Fresh aggregate balance still shows household import, but native PV can
    # replace the whole charge command. Paid site import alone is not benefit.
    assert (
        charge_observation_reason(**common, pv_kw=3.12, grid_import_kw=0) == "solar_now_sufficient"
    )
    assert (
        charge_observation_reason(**common, pv_kw=1, grid_import_kw=6)
        == "charge_source_inconsistent"
    )
    assert charge_observation_reason(**common, pv_kw=1, grid_import_kw=2 / s.eta_charge) is None


@pytest.mark.parametrize("pv_kw", [0, 1, 3])
def test_pv_increase_can_replace_grid_without_reducing_charge_target(pv_kw):
    from energy_optimizer.charge_strategy import charge_observation_reason

    s = Settings(_env_file=None, battery_control_charge_strategy="pv_first")
    common = dict(settings=s, requested_kw=6, battery_kw=6, load_kw=1,
                  grid_export_kw=0, site_limit_kw=14)
    assert charge_observation_reason(
        **common, pv_kw=pv_kw, grid_import_kw=1 + 6 / s.eta_charge - pv_kw,
    ) is None
    # A real physical fault still rejects the command.
    assert charge_observation_reason(
        **{**common, "battery_kw": -1}, pv_kw=1, grid_import_kw=6 / s.eta_charge,
    ) == "charge_power_outside_bound"
