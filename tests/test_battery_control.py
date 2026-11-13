from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest

from energy_optimizer.battery_control import (
    ControlDirection,
    PlanModeSnapshot,
    intent_from_plan_mode,
    require_neutral_before_reversal,
)
from energy_optimizer.capabilities import EffectiveCapabilities
from energy_optimizer.config import Settings
from energy_optimizer.mode_optimiser import Mode


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "db": ":memory:",
        "battery_control_deadband_kw": 0.12,
        "battery_control_grid_charge_enabled": True,
        "battery_export_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def step(**overrides: object) -> PlanModeSnapshot:
    base = PlanModeSnapshot(
        interval_start=dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC),
        dt_hours=0.25,
        mode=Mode.LOCAL_MSC,
        commanded_battery_kwh=0.0,
        grid_import_kwh=0.0,
        grid_export_kwh=0.0,
    )
    return replace(base, **overrides)


def intent(plan_step: PlanModeSnapshot, **overrides: object):  # noqa: ANN201
    values: dict[str, object] = {
        "settings": settings(),
        "capabilities": EffectiveCapabilities(10.0, 5.0, 5.0, 6.0, 11.0, 6.6),
        "source_run_id": "run",
        "now": dt.datetime(2026, 8, 8, 12, 5, tzinfo=dt.UTC),
        "expiry": dt.datetime(2026, 8, 8, 12, 15, tzinfo=dt.UTC),
    }
    values.update(overrides)
    return intent_from_plan_mode(plan_step, **values)  # type: ignore[arg-type]


def test_local_mode_maps_to_idle() -> None:
    result = intent(step(grid_import_kwh=0.4))
    assert result.direction is ControlDirection.IDLE
    assert result.requested_power_kw == 0.0


def test_grid_charge_maps_command_energy_to_power() -> None:
    result = intent(
        step(
            mode=Mode.GRID_CHARGE,
            commanded_battery_kwh=1.0,
            grid_import_kwh=1.1,
        )
    )
    assert result.direction is ControlDirection.CHARGE
    assert result.grid_charge is True
    assert result.requested_power_kw == pytest.approx(4.0)


def test_grid_charge_physical_gate_is_enforced() -> None:
    with pytest.raises(ValueError, match="GRID_CHARGE"):
        intent(
            step(mode=Mode.GRID_CHARGE, commanded_battery_kwh=1.0),
            settings=settings(battery_control_grid_charge_enabled=False),
        )


def test_export_uses_total_commanded_discharge() -> None:
    result = intent(
        step(mode=Mode.EXPORT, commanded_battery_kwh=0.75, grid_export_kwh=0.45)
    )
    assert result.direction is ControlDirection.DISCHARGE
    assert result.export is True
    assert result.requested_power_kw == pytest.approx(3.0)
    assert result.cutoff_soc_pct == 15.0


@pytest.mark.parametrize("cutoff", [0.0, 5.0, 30.0])
def test_export_cutoff_never_undercuts_planner_reserve(cutoff: float) -> None:
    result = intent(
        step(mode=Mode.EXPORT, commanded_battery_kwh=0.75, grid_export_kwh=0.45),
        settings=settings(battery_soc_min_pct=20.0),
        cutoff_soc_pct=cutoff,
    )
    assert result.cutoff_soc_pct == max(20.0, cutoff)


def test_export_preserves_operating_reserve_with_fixed_zero_native_cutoff() -> None:
    result = intent(
        step(mode=Mode.EXPORT, commanded_battery_kwh=0.75, grid_export_kwh=0.45),
        settings=settings(battery_soc_min_pct=10.0),
    )
    assert result.cutoff_soc_pct == 10.0


def test_export_physical_gate_is_enforced() -> None:
    with pytest.raises(ValueError, match="EXPORT"):
        intent(
            step(mode=Mode.EXPORT, commanded_battery_kwh=0.5),
            settings=settings(battery_export_enabled=False),
        )


@pytest.mark.parametrize("mode", [Mode.GRID_CHARGE, Mode.EXPORT])
@pytest.mark.parametrize("commanded_battery_kwh", [0.01, 0.03])
def test_at_or_below_deadband_exception_maps_to_idle(
    mode: Mode, commanded_battery_kwh: float
) -> None:
    result = intent(
        step(mode=mode, commanded_battery_kwh=commanded_battery_kwh)
    )
    assert result.direction is ControlDirection.IDLE


@pytest.mark.parametrize("mode", [Mode.GRID_CHARGE, Mode.EXPORT])
@pytest.mark.parametrize("power,expected", [
    (0.120000562, 0.0), (0.1399, 0.0), (0.1409, 0.14), (1.234567, 1.234),
])
def test_command_admission_has_headroom_and_register_resolution(mode, power, expected):
    exchange = {"grid_import_kwh" if mode is Mode.GRID_CHARGE else "grid_export_kwh": 0.25}
    result = intent(step(mode=mode, commanded_battery_kwh=power * 0.25, **exchange))
    assert result.requested_power_kw == expected
    assert (result.direction is ControlDirection.IDLE) == (expected == 0)
    assert settings().battery_control_min_command_kw == 0.14


@pytest.mark.parametrize(
    "mode,exchange",
    [(Mode.GRID_CHARGE, {"grid_import_kwh": 0.05}), (Mode.EXPORT, {"grid_export_kwh": 0.05})],
)
def test_exception_below_actionable_meter_effect_maps_to_idle(
    mode: Mode, exchange: dict[str, float]
) -> None:
    result = intent(
        step(mode=mode, commanded_battery_kwh=0.125, **exchange)
    )

    assert result.direction is ControlDirection.IDLE


def test_rounded_actionable_meter_effect_remains_actionable() -> None:
    result = intent(
        step(
            dt_hours=1 / 12,
            mode=Mode.EXPORT,
            commanded_battery_kwh=0.1,
            grid_export_kwh=0.041667,
        ),
        now=dt.datetime(2026, 8, 8, 12, 2, tzinfo=dt.UTC),
        expiry=dt.datetime(2026, 8, 8, 12, 5, tzinfo=dt.UTC),
    )

    assert result.direction is ControlDirection.DISCHARGE


def test_contradictory_grid_exchange_is_rejected() -> None:
    with pytest.raises(ValueError, match="simultaneous import and export"):
        intent(step(grid_import_kwh=0.3, grid_export_kwh=0.3))


def test_expired_or_non_current_interval_is_rejected() -> None:
    with pytest.raises(ValueError, match="expired|current"):
        intent(
            step(),
            now=dt.datetime(2026, 8, 8, 12, 20, tzinfo=dt.UTC),
        )
    with pytest.raises(ValueError, match="expired|current"):
        intent(
            step(),
            now=dt.datetime(2026, 8, 8, 11, 50, tzinfo=dt.UTC),
        )


def test_direction_reversal_requires_neutral_transition() -> None:
    assert require_neutral_before_reversal(ControlDirection.CHARGE, ControlDirection.DISCHARGE)
    assert require_neutral_before_reversal(ControlDirection.DISCHARGE, ControlDirection.CHARGE)
    assert not require_neutral_before_reversal(ControlDirection.CHARGE, ControlDirection.IDLE)
    assert not require_neutral_before_reversal(ControlDirection.CHARGE, ControlDirection.CHARGE)
