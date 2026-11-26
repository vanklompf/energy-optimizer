from __future__ import annotations

import math

import pytest

from energy_optimizer.config import PvPlane, Settings


def test_derived_efficiencies_and_soc(monkeypatch) -> None:
    monkeypatch.setenv("EO_BATTERY_ROUND_TRIP_EFFICIENCY", "0.9")
    monkeypatch.setenv("EO_BATTERY_CAPACITY_KWH", "18.08")
    monkeypatch.setenv("EO_BATTERY_SOC_MIN_PCT", "20")
    monkeypatch.setenv("EO_BATTERY_SOC_MAX_PCT", "100")
    s = Settings(db=":memory:")
    assert abs(s.eta_charge - math.sqrt(0.9)) < 1e-9
    assert abs(s.eta_discharge - math.sqrt(0.9)) < 1e-9
    assert abs(s.soc_min_kwh - 18.08 * 0.20) < 1e-9
    assert abs(s.soc_max_kwh - 18.08) < 1e-9


def test_step_hours() -> None:
    s = Settings(db=":memory:", step_minutes=15)
    assert s.step_hours == 0.25


def test_price_window_bound_never_discards_published_prices() -> None:
    # The bound is a fetch window, not the planning horizon. Pstryk peaks at roughly 34h
    # of forward coverage just after the day-ahead publication, so the bound must stay
    # above that or real published prices would be thrown away.
    s = Settings(db=":memory:")
    assert s.optimise_horizon_hours >= 36
    assert 0 < s.optimise_min_price_hours <= 10


def test_load_history_bootstrap_defaults_cover_forecast_lookback() -> None:
    s = Settings(db=":memory:")
    assert s.pstryk_history_bootstrap_days == 28
    assert s.pstryk_meter_history_bootstrap_days == 28
    assert s.telemetry_history_bootstrap_days == 28


@pytest.mark.parametrize("reserve,maximum", [(-1, 100), (20, 15), (15, 101)])
def test_battery_soc_thresholds_must_be_ordered(reserve: float, maximum: float) -> None:
    with pytest.raises(ValueError, match="0.*reserve.*maximum"):
        Settings(
            db=":memory:",
            battery_soc_min_pct=reserve,
            battery_soc_max_pct=maximum,
        )


def test_pv_planes_from_json_env(monkeypatch) -> None:
    monkeypatch.setenv(
        "EO_PV_PLANES",
        '[{"peak_kwp":4.0,"tilt":30,"azimuth":-45},{"peak_kwp":3.0,"tilt":30,"azimuth":45}]',
    )
    s = Settings(db=":memory:")
    assert len(s.pv_planes) == 2
    assert isinstance(s.pv_planes[0], PvPlane)
    assert s.pv_planes[0].peak_kwp == 4.0
    assert s.pv_planes[1].azimuth == 45
    assert set(PvPlane.model_fields) == {"peak_kwp", "tilt", "azimuth"}


def test_pv_plane_json_ignores_removed_inverter_limit(monkeypatch) -> None:
    monkeypatch.setenv(
        "EO_PV_PLANES",
        '[{"peak_kwp":7.0,"tilt":35,"azimuth":-37.3,"inverter_limit_kw":6.0}]',
    )
    s = Settings(db=":memory:")
    assert s.pv_planes[0].model_dump() == {"peak_kwp": 7.0, "tilt": 35.0, "azimuth": -37.3}


def test_solcast_is_not_a_configured_provider() -> None:
    assert "solcast_api_key" not in Settings.model_fields
    with pytest.raises(ValueError, match="pv_forecast_provider"):
        Settings(db=":memory:", pv_forecast_provider="solcast")  # type: ignore[arg-type]


def test_ev_control_settings_have_safe_homelab_defaults() -> None:
    s = Settings(db=":memory:")
    assert s.ev_control_enabled is False
    assert s.ev_switch_entity == "switch.ev_charger"
    assert s.ev_soc_entity == "sensor.ev_state_of_charge"
    assert s.ev_charging_status_entity == "sensor.ev_charging_status"
    assert s.ev_charge_to_100_entity == "input_boolean.ev_charge_to_100_once"
    assert s.ev_unplugged_status == "3"
    assert s.ev_start_charging_statuses == ["2"]
    assert "0" in s.ev_active_charging_statuses
    assert "16" not in s.ev_active_charging_statuses
    assert s.ev_capacity_kwh == 10.9
    assert s.ev_charge_power_kw == 1.8
    assert s.ev_minimum_target_soc_pct == 50.0
    assert s.ev_morning_target_soc_pct == 100.0
    assert s.ev_departure_hour == 9
    assert s.ev_min_on_minutes == 5
    assert s.ev_min_off_minutes == 5
    assert s.ev_power_start_grace_minutes == 5
    assert s.ev_min_charging_power_kw == 0.1
    assert s.ev_relay_settle_seconds == 5.0
    assert s.ev_relay_verify_interval_seconds == 2.0
    assert s.ev_relay_verify_timeout_seconds == 30.0
    assert s.ev_relay_failure_backoff_minutes == 30
    assert s.ev_forecast_surplus_factor == 0.8


@pytest.mark.parametrize("target", [-1, 101, float("nan"), float("inf")])
def test_morning_ev_target_rejects_invalid_percentages(target) -> None:
    with pytest.raises(ValueError, match="ev_morning_target_soc_pct"):
        Settings(_env_file=None, ev_morning_target_soc_pct=target)


def test_ev_targets_are_independently_configurable_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("EO_EV_MORNING_TARGET_SOC_PCT", "85")
    monkeypatch.setenv("EO_EV_MINIMUM_TARGET_SOC_PCT", "40")
    settings = Settings(_env_file=None)
    assert settings.ev_morning_target_soc_pct == 85
    assert settings.ev_minimum_target_soc_pct == 40


def test_battery_control_defaults_are_non_actuating() -> None:
    s = Settings(db=":memory:")
    assert s.battery_capacity_kwh is None
    assert s.battery_max_charge_kw is None
    assert s.battery_max_discharge_kw is None
    assert s.site_import_limit_kw is None
    assert s.site_export_limit_kw is None
    assert s.inverter_limit_kw is None
    assert s.mode == "dry_run"
    assert s.battery_control_enabled is False
    assert s.battery_actuation_live is False
    assert s.battery_export_enabled is False
    assert s.battery_control_grid_charge_enabled is False
    assert s.battery_control_remote_ems_switch_entity == (
        "switch.sigen_plant_remote_ems_controlled_by_home_assistant"
    )
    assert s.battery_control_mode_select_entity == ("select.sigen_plant_remote_ems_control_mode")
    assert "battery_control_mode_standby" not in Settings.model_fields
    assert "battery_control_mode_charge_grid_first" not in Settings.model_fields
    assert "battery_control_command_mode" not in Settings.model_fields
    assert "battery_control_fallback_mode" not in Settings.model_fields
    assert "battery_control_discharge_command_mode" not in Settings.model_fields
    assert "battery_control_max_power_step_kw" not in Settings.model_fields
    assert "battery_control_max_charge_kw" not in Settings.model_fields
    assert "battery_control_max_discharge_kw" not in Settings.model_fields
    assert "battery_control_max_grid_import_kw" not in Settings.model_fields
    assert "battery_control_max_grid_export_kw" not in Settings.model_fields
    assert s.battery_control_export_command_mode == "Command Discharging (ESS First)"
    assert s.battery_control_export_pv_command_mode == "Command Discharging (PV First)"
    assert s.terminal_soc_salvage_auto is True
    assert s.battery_control_local_charge_limit_kw is None
    assert s.battery_control_local_discharge_limit_kw is None
    assert s.battery_control_local_charge_cutoff_pct is None
    assert "battery_control_device_discharge_cutoff_pct" not in Settings.model_fields
    assert "battery_control_local_discharge_cutoff_pct" not in Settings.model_fields
    assert s.battery_soc_max_pct == 100.0
    assert s.battery_control_max_soc_pct == 100.0
    assert s.battery_control_standby_neutral_band_kw == 0.12
    assert s.battery_control_deadband_kw == 0.12
    assert s.battery_control_min_actionable_meter_effect_kw == 0.50
    assert s.battery_control_fixed_activation_cost_pln == 0.10
    assert s.battery_control_physical_verify_timeout_seconds >= 15.0
    # Direction flags default off: a fresh dry_run plan is LOCAL_MSC-only.
    assert "allow_grid_charging" not in Settings.model_fields
    assert "allow_battery_export" not in Settings.model_fields


def _control_kwargs(**overrides: object) -> dict[str, object]:
    """Minimal kwargs that satisfy control-mode startup validation."""
    base: dict[str, object] = {
        "db": ":memory:",
        "mode": "control",
        "battery_control_enabled": True,
        "battery_control_grid_charge_enabled": True,
        "battery_export_enabled": True,
        "site_import_limit_kw": 11.0,
        "site_export_limit_kw": 6.6,
        "inverter_limit_kw": 6.0,
        "battery_control_local_charge_limit_kw": 8.8,
        "battery_control_local_discharge_limit_kw": 9.6,
        "battery_control_local_charge_cutoff_pct": 100.0,
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "removed_name",
    [
        "battery_control_device_discharge_cutoff_pct",
        "battery_control_local_discharge_cutoff_pct",
    ],
)
def test_native_discharge_cutoff_is_fixed_and_not_exposed(monkeypatch, removed_name: str) -> None:
    monkeypatch.setenv(f"EO_{removed_name.upper()}", "90")
    settings = Settings(**_control_kwargs(
        battery_soc_min_pct=10.0, **{removed_name: 90.0},
    ))  # type: ignore[arg-type]
    assert settings.local_restore_values()[3] == 0.0
    assert settings.battery_soc_min_pct == 10.0
    assert removed_name not in settings.model_dump()
    assert removed_name not in Settings.model_json_schema()["properties"]


def test_control_mode_requires_battery_control_enabled() -> None:
    Settings(**_control_kwargs())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="battery_control_enabled"):
        Settings(**_control_kwargs(battery_control_enabled=False))  # type: ignore[arg-type]


def test_control_mode_allows_direction_flags_off() -> None:
    Settings(
        **_control_kwargs(
            battery_control_grid_charge_enabled=False,
            battery_export_enabled=False,
        )
    )  # type: ignore[arg-type]


def test_removed_soc_floors_are_not_configurable(monkeypatch) -> None:
    for name in ("battery_hard_soc_min_pct", "battery_control_min_soc_pct"):
        assert name not in Settings.model_fields
        monkeypatch.setenv(f"EO_{name.upper()}", "90")
    s = Settings(**_control_kwargs(battery_soc_min_pct=25.0))  # type: ignore[arg-type]
    assert s.battery_soc_min_pct == 25.0
    assert "battery_hard_soc_min_pct" not in s.model_dump()
    assert "battery_control_min_soc_pct" not in s.model_dump()


def test_dry_run_with_direction_flags_does_not_actuate() -> None:
    s = Settings(
        db=":memory:",
        battery_control_grid_charge_enabled=True,
        battery_export_enabled=True,
    )
    assert s.mode == "dry_run"
    assert s.battery_control_enabled is False
    assert s.battery_actuation_live is False


@pytest.mark.parametrize(
    "field,value,match",
    [
        ("battery_control_remote_ems_switch_entity", "", "entity"),
        ("battery_control_mode_select_entity", "", "entity"),
        ("battery_control_charge_limit_entity", "", "entity"),
        ("battery_control_discharge_limit_entity", "", "entity"),
        ("battery_control_charge_cutoff_entity", "", "entity"),
        ("battery_control_discharge_cutoff_entity", "", "entity"),
        ("battery_control_export_command_mode", "Maximum Self Consumption", "discharging mode"),
        (
            "battery_control_export_pv_command_mode",
            "Maximum Self Consumption",
            "discharging mode",
        ),
        ("battery_max_charge_kw", 0.0, "greater than 0"),
        ("battery_max_discharge_kw", -1.0, "greater than 0"),
        ("battery_control_physical_verify_timeout_seconds", 14.9, "15|physical|verify"),
        (
            "battery_control_min_actionable_meter_effect_kw",
            0.12,
            "actionable.*exceed|deadband",
        ),
        ("battery_control_cadence_seconds", 0, "cadence|positive|non.?positive"),
        ("battery_control_max_plan_age_seconds", -1, "plan.?age|positive|non.?positive"),
        (
            "battery_control_max_soc_pct",
            101.0,
            "SoC|soc|ordered|reserve|maximum|minimum",
        ),
    ],
)
def test_battery_control_startup_rejects_invalid_config(
    field: str, value: object, match: str
) -> None:
    kwargs = _control_kwargs(**{field: value})
    with pytest.raises(ValueError, match=match):
        Settings(**kwargs)  # type: ignore[arg-type]


def test_control_mode_requires_local_restore_values() -> None:
    with pytest.raises(ValueError, match="local restore"):
        Settings(**_control_kwargs(battery_control_local_charge_limit_kw=None))  # type: ignore[arg-type]


def test_direction_gates_use_canonical_environment_names(monkeypatch) -> None:
    monkeypatch.setenv("EO_BATTERY_CONTROL_GRID_CHARGE_ENABLED", "true")
    monkeypatch.setenv("EO_BATTERY_EXPORT_ENABLED", "true")

    settings = Settings(db=":memory:")

    assert settings.battery_control_grid_charge_enabled is True
    assert settings.battery_export_enabled is True
