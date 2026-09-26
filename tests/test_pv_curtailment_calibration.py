"""Calibration must learn available sunlight, not commanded PV suppression."""

import datetime as dt

import pytest
from sqlalchemy import select

from energy_optimizer.planning import PlanningMixin
from energy_optimizer.store import (
    BatteryActionRow,
    BatteryCommandEvent,
    Forecast,
    Run,
    Store,
    Telemetry,
)

UTC = dt.UTC
BASE = dt.datetime(2026, 9, 25, 8, tzinfo=UTC)


def history(powers=(1.2, 1.2, 1.2, 0.0, 0.0)):
    planner = PlanningMixin()
    planner.store = Store(":memory:")
    planner.store.create_all()
    with planner.store.session() as session:
        session.add(
            Run(
                run_id="raw",
                ts=BASE - dt.timedelta(hours=1),
                mode="dry_run",
                horizon_hours=24,
                known_price_hours=24,
                status="ok",
            )
        )
        for index, power in enumerate(powers):
            hour = BASE + dt.timedelta(hours=index)
            session.add(
                Forecast(
                    run_id="raw", interval_start=hour, kind="pv_raw", value=1.0, confidence="ok"
                )
            )
            for minute in range(0, 60, 5):
                session.add(
                    Telemetry(
                        ts=hour + dt.timedelta(minutes=minute),
                        pv_kw=power,
                        soc_pct=50,
                        batt_charge_kw=0,
                        batt_discharge_kw=0,
                        grid_export_kw=0,
                        grid_import_kw=0,
                        load_kw=1,
                        ems_mode="Maximum Self Consumption",
                        stale=False,
                    )
                )
    return planner, BASE + dt.timedelta(hours=len(powers))


def action(planner, start, terminal, **overrides):
    values = dict(
        action_id="charge",
        interval_start=start.replace(minute=0),
        interval_end=start.replace(minute=0) + dt.timedelta(hours=1),
        kind="GRID_CHARGE",
        status="COMPLETED",
        requested_power_kw=3,
        target_energy_kwh=1,
        cutoff_soc_pct=95,
        started_at=start,
        terminal_at=terminal,
        observed_state="LOCAL_MSC",
    )
    values.update(overrides)
    with planner.store.session() as session:
        session.add(BatteryActionRow(**values))


def test_partial_hour_entry_and_restore_exclude_control_induced_zero():
    planner, now = history()
    action(
        planner, BASE + dt.timedelta(hours=3, minutes=59), BASE + dt.timedelta(hours=4, minutes=1)
    )
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)
    # Calibration is a read-only selector, never a rewrite of measured or raw PV.
    with planner.store.session() as session:
        assert [r.value for r in session.scalars(select(Forecast))] == [1.0] * 5
        assert sum(r.pv_kw or 0 for r in session.scalars(select(Telemetry))) == pytest.approx(43.2)


@pytest.mark.parametrize(
    "overrides",
    [
        {"terminal_at": None, "status": "ACTIVE"},
        {"status": "RECOVERY_REQUIRED", "observed_state": "RECOVERY_REQUIRED"},
        {"started_at": None, "active_at": BASE + dt.timedelta(hours=3), "terminal_at": None},
        {"started_at": None, "status": "STARTING", "attempt_count": 1, "terminal_at": None},
    ],
)
def test_ambiguous_action_boundaries_exclude_until_verified_local(overrides):
    planner, now = history()
    action(planner, BASE + dt.timedelta(hours=3), BASE + dt.timedelta(hours=4), **overrides)
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)


@pytest.mark.parametrize(
    "fields",
    [
        {"ems_mode": "Command Charging (Grid First)"},
        {"ems_mode": "Command Charging (PV First)"},
        {"ems_mode": "Standby"},
        {"soc_pct": 99.0},
    ],
)
def test_telemetry_suppression_evidence_without_action_record(fields):
    planner, now = history()
    with planner.store.session() as session:
        for row in session.scalars(
            select(Telemetry).where(Telemetry.ts >= BASE + dt.timedelta(hours=3))
        ):
            for name, value in fields.items():
                setattr(row, name, value)
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)


@pytest.mark.parametrize("recovery", ["action", "event"])
def test_later_verified_restore_bounds_old_unfinished_action(recovery):
    planner, now = history((0.0, 0.0, 1.2, 1.2, 1.2))
    action(
        planner,
        BASE - dt.timedelta(days=8),
        None,
        status="RECOVERY_REQUIRED",
        observed_state="RECOVERY_REQUIRED",
    )
    restored = BASE + dt.timedelta(hours=2)
    if recovery == "action":
        action(planner, BASE + dt.timedelta(hours=1), restored, action_id="later")
    else:
        with planner.store.session() as session:
            session.add(
                BatteryCommandEvent(
                    event_id="recovery",
                    created_at=restored,
                    phase="RESTORE",
                    observed_state="LOCAL_MSC",
                    physical_json='{"verified": true}',
                )
            )
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)


@pytest.mark.parametrize(
    "zone", [dt.timezone(dt.timedelta(hours=2)), dt.timezone(dt.timedelta(hours=-5))]
)
def test_completed_hour_cutoff_is_utc_even_when_now_has_an_offset(zone):
    planner, _ = history((1.2, 1.2, 1.2, 0.0))
    now = (BASE + dt.timedelta(hours=3, minutes=30)).astimezone(zone)
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)


def test_unowned_command_event_includes_transaction_latency_before_hour_boundary():
    planner, now = history()
    with planner.store.session() as session:
        session.add(
            BatteryCommandEvent(
                event_id="entry",
                phase="ENTRY",
                created_at=BASE + dt.timedelta(hours=4, seconds=1),
                observed_state="ACTIVE",
                latency_ms=2000,
            )
        )
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)


def test_insufficient_clean_evidence_publishes_exclusion_diagnostics(caplog):
    planner, now = history((1.2, 1.2, 0, 0, 0))
    action(planner, BASE + dt.timedelta(hours=2), None, status="ACTIVE")
    with caplog.at_level("INFO", logger="energy_optimizer.planning"):
        assert planner._pv_correction_ratio(now) == 1.0
    diagnostics = planner.pv_calibration_diagnostics
    assert diagnostics["status"] == "insufficient_clean_evidence"
    assert diagnostics["daylight_forecast_hours"] == 5
    assert diagnostics["clean_hours"] == 2
    assert diagnostics["selected_hours"] == 2
    assert diagnostics["excluded_hours"]["control_overlap"] == 3
    assert diagnostics["clean_coverage_ratio"] == pytest.approx(0.4)
    assert "insufficient_clean_evidence" in caplog.text


@pytest.mark.parametrize("power, expected", [(1.2, 1.2), (0.1, 0.5), (2.0, 1.5)])
def test_normal_calibration_and_clamping_are_unchanged(power, expected):
    planner, now = history((power,) * 3)
    assert planner._pv_correction_ratio(now) == pytest.approx(expected)
    assert planner.pv_calibration_diagnostics["clean_coverage_ratio"] == 1.0


def test_exact_restore_boundary_does_not_exclude_next_hour():
    planner, now = history((0.0, 1.2, 1.2, 1.2))
    action(planner, BASE, BASE + dt.timedelta(hours=1))
    assert planner._pv_correction_ratio(now.replace(tzinfo=None)) == pytest.approx(1.2)


def test_unattempted_cancelled_plan_does_not_exclude_clean_hours():
    planner, now = history((1.2,) * 3)
    action(planner, BASE, now, started_at=None, status="CANCELLED")
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)


def test_incomplete_telemetry_hour_is_not_weather_evidence():
    planner, now = history((1.2, 1.2, 1.2, 0))
    with planner.store.session() as session:
        for row in session.scalars(
            select(Telemetry).where(Telemetry.ts >= BASE + dt.timedelta(hours=3, minutes=5))
        ):
            session.delete(row)
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)
    assert planner.pv_calibration_diagnostics["excluded_hours"]["incomplete_telemetry"] == 1


def test_exclude_before_taking_latest_twelve_clean_hours():
    planner, now = history((1.2,) * 12 + (0.0,) * 12)
    action(planner, BASE + dt.timedelta(hours=12), None, status="ACTIVE")
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)
    assert planner.pv_calibration_diagnostics["selected_hours"] == 12


@pytest.mark.parametrize("physical", [None, "malformed", "[]", '{"verified": false}'])
def test_unverified_restore_event_does_not_end_exclusion(physical):
    planner, now = history()
    action(
        planner,
        BASE + dt.timedelta(hours=3),
        None,
        status="RECOVERY_REQUIRED",
        observed_state="RECOVERY_REQUIRED",
    )
    with planner.store.session() as session:
        session.add(
            BatteryCommandEvent(
                event_id="restore",
                created_at=BASE + dt.timedelta(hours=4),
                phase="RESTORE",
                observed_state="LOCAL_MSC",
                physical_json=physical,
            )
        )
    assert planner._pv_correction_ratio(now) == pytest.approx(1.2)
