"""R5: setpoint settling uses the monitor bounds and independent source reports."""
from __future__ import annotations

import asyncio
import datetime as dt
import time
from dataclasses import replace

import pytest

from energy_optimizer.charge_strategy import charge_observation_reason
from test_sigenergy_control import (
    FakePhysical,
    _armed_ha,
    _discharge_intent,
    _discharge_settings,
    _intent,
    _phys,
    _stepping_controller,
)


def response_site(export, samples):
    settings = _discharge_settings(battery_export_enabled=True)
    controller = _stepping_controller(_armed_ha(settings), FakePhysical(
        samples, freeze_timestamps=True,
    ), settings, step=0.2)
    return settings, controller


async def verify(controller, started, export=False):
    if export:
        return await controller._verify_discharge_command(
            _discharge_intent(power=1, export=True), min_kw=0.5,
            commanded_mode="Command Discharging (ESS First)",
            commanded_discharge_limit_kw=1, soc_floor_pct=15,
            command_started_at=started, cancel_event=None,
        )
    return await controller._verify_charge_command(
        _intent(power=0.47434), min_kw=0.23717,
        commanded_mode="Command Charging (Grid First)",
        commanded_charge_limit_kw=0.47434, command_started_at=started, cancel_event=None,
    )


def sample(started, seconds, *, export=False, power=None):
    return _phys(
        (-1 if export else 0.474) if power is None else power,
        grid_in=0 if export else 0.8, grid_out=0.7 if export else 0,
        load_kw=0.3, ems_mode=("Command Discharging (ESS First)" if export
                               else "Command Charging (Grid First)"),
        updated_at=started + dt.timedelta(seconds=seconds),
    )


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("advancing", [False, True])
async def test_verification_counts_source_reports_not_http_polls(export, advancing):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    first = sample(started, 1, export=export)
    samples = [first] * 5
    if advancing:
        samples += [sample(started, i, export=export) for i in [2, 3]]
    _, controller = response_site(export, samples)
    passed, reason = await verify(controller, started, export)
    assert passed is advancing
    assert reason == (None if advancing else "awaiting_distinct_samples")
    assert controller._command_verification["samples"] == (3 if advancing else 1)
    assert sum(e["phase"] == "command_observation" for e in controller._timeline) == (
        3 if advancing else 1
    )


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("channel", ["unused_zero", "active_grid", "battery"])
async def test_old_unused_zero_does_not_waive_active_power_freshness(export, channel):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    field = {
        "unused_zero": "grid_import_updated_at" if export else "grid_export_updated_at",
        "active_grid": "grid_export_updated_at" if export else "grid_import_updated_at",
        "battery": "battery_power_updated_at",
    }[channel]
    samples = [replace(sample(started, i, export=export), **{
        field: started - dt.timedelta(hours=2),
    }) for i in (1, 2, 3)]
    _, controller = response_site(export, samples)
    expected = ((True, None) if channel == "unused_zero" else
                (False, "stale_source:" + field.removesuffix("_updated_at")))
    assert await verify(controller, started, export) == expected


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("fault", ["missing", "future"])
async def test_unused_zero_still_requires_a_valid_source_timestamp(export, fault):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    field = "grid_import_updated_at" if export else "grid_export_updated_at"
    source = None if fault == "missing" else dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    samples = [replace(sample(started, i, export=export), **{field: source})
               for i in (1, 2, 3)]
    _, controller = response_site(export, samples)
    reason = "stale_timestamp_missing" if fault == "missing" else "source_timestamp_future"
    assert await verify(controller, started, export) == (
        False, reason + ":" + field.removesuffix("_updated_at"),
    )


@pytest.mark.parametrize("settles", [False, True])
async def test_charge_step_down_rejects_old_power_until_three_tracking_reports(settles):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    old = sample(started, 1, power=2.95666)
    samples = [old] * 4
    if settles:
        samples += [sample(started, i) for i in [2, 3, 4]]
    settings, controller = response_site(False, samples)
    passed, reason = await verify(controller, started)
    assert passed is settles
    assert reason == (None if settles else "charge_power_outside_bound")
    rejected = next(e for e in controller._timeline if e["phase"] == "command_observation")
    assert rejected["battery_kw"] == 2.95666
    assert rejected["rejection_reason"] == "charge_power_outside_bound"
    assert rejected["source_times"]["battery"] == old.battery_power_updated_at.isoformat()
    assert charge_observation_reason(
        settings=settings, requested_kw=0.47434, battery_kw=old.battery_power_kw,
        load_kw=old.load_power_kw, pv_kw=0, grid_import_kw=old.grid_import_kw,
        grid_export_kw=0, site_limit_kw=11,
    ) == rejected["rejection_reason"]


@pytest.mark.parametrize("fault,reason", [
    ("pre_write", "stale_pre_command:battery_power"),
    ("missing_time", "stale_timestamp_missing:battery_power"),
    ("future_time", "source_timestamp_future:battery_power"),
    ("opposite", "battery_charge_below_min"),
    ("site_limit", "charge_grid_flow_unsafe"),
])
async def test_invalid_response_never_completes_entry(fault, reason):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    power = sample(started, 1)
    if fault == "pre_write":
        power = replace(power, battery_power_updated_at=started - dt.timedelta(milliseconds=2))
    elif fault == "missing_time":
        power = replace(power, battery_power_updated_at=None)
    elif fault == "future_time":
        power = replace(power, battery_power_updated_at=dt.datetime.now(dt.UTC)
                        + dt.timedelta(seconds=1))
    elif fault == "opposite":
        power = replace(power, battery_power_kw=-2)
    elif fault == "site_limit":
        power = replace(power, grid_import_kw=15)
    _, controller = response_site(False, [power])
    assert await verify(controller, started) == (False, reason)
    assert controller._command_verification["verified"] is False


async def test_pending_command_read_has_a_real_deadline(monkeypatch):
    started = dt.datetime.now(dt.UTC)
    _, controller = response_site(False, [])
    controller._settings = controller._settings.model_copy(update={
        "battery_control_physical_verify_timeout_seconds": 0.01,
    })

    async def hang():
        await asyncio.Event().wait()

    monkeypatch.setattr(controller, "_read_physical", hang)
    monkeypatch.setattr(controller, "_monotonic", time.monotonic)
    assert await asyncio.wait_for(verify(controller, started), 1) == (
        False, "command_read_deadline_expired",
    )
    assert controller._timeline[-1]["phase"] == "command_power_timeout"
    assert controller._command_verification["deadline_phase"] == "read"


async def test_observation_deadline_preserves_physical_nonresponse(monkeypatch):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    _, controller = response_site(True, [sample(started, 1, export=True, power=0)])
    controller._settings = controller._settings.model_copy(update={
        "battery_control_physical_verify_timeout_seconds": 0.01,
    })
    monkeypatch.setattr(controller, "_sleep", asyncio.sleep)
    monkeypatch.setattr(controller, "_monotonic", time.monotonic)
    assert await verify(controller, started, export=True) == (False, "battery_discharge_below_min")
    assert controller._command_verification["last_sample_rejection"] == (
        "battery_discharge_below_min"
    )
    assert controller._command_verification["deadline_phase"] == "observation"


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("field", ["battery_power_kw", "grid_import_kw", "soc_pct"])
async def test_nonfinite_response_never_qualifies(export, field):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=10)
    samples = [replace(sample(started, i, export=export), **{field: float("nan")})
               for i in [1, 2, 3]]
    _, controller = response_site(export, samples)
    assert await verify(controller, started, export) == (False, "command_telemetry_invalid")
