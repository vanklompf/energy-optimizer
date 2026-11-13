from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest
from sqlalchemy import select

from energy_optimizer.config import PvPlane, Settings
from energy_optimizer.ev import EvRequirements, apply_ev_shortfall_warning
from energy_optimizer.ev_control import (
    EvControlDecision,
    apply_ev_relay_decision,
    ev_fault_status,
    ev_live_state,
    relay_failure_backoff_decision,
)
from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    HaState,
)
from energy_optimizer.planning import (
    has_complete_telemetry_coverage,
    hourly_from_map,
    regular_state_samples,
    soc_pct_or_reserve,
)
from energy_optimizer.pstryk_client import MeterFrame
from energy_optimizer.safety import SafetyReport, Status
from energy_optimizer.service import Service
from energy_optimizer.store import (
    EvControlStatus,
    EvTelemetry,
    Forecast,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    Store,
    Telemetry,
    utcnow,
)


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.parametrize("failure_stage", ["prepare", "forecast", "solver", "publication"])
async def test_failed_attempt_is_atomic_blocks_old_ev_and_recovers(monkeypatch, failure_stage):
    from sqlalchemy import event

    settings = _settings()
    settings.ev_control_enabled = True
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 9, 5, 12, 5, tzinfo=dt.UTC)
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    with store.session() as session:
        session.add(_run("old", now - dt.timedelta(minutes=1)))
        session.add(PlanStep(run_id="old", interval_start=now.replace(minute=0),
                             dt_hours=0.25, ev_planned_on=True))
        session.add(Price(interval_start=now.replace(minute=0), buy_gross=1,
                          full_price=1, sell_gross=0.5, source="api"))
        session.add(Telemetry(ts=now, soc_pct=50, pv_kw=0, load_kw=1,
                              grid_import_kw=1, grid_export_kw=0,
                              batt_charge_kw=0, batt_discharge_kw=0, stale=False))

    async def forecast(*args):
        if failure_stage == "forecast":
            raise RuntimeError("forecast boom")
        start = now.replace(minute=0)
        return ({start: 0.0}, {start: 1.0}, "ok", "ok", 1.0, {start: "ok"}, {})

    async def prepare():
        if failure_stage == "prepare":
            raise RuntimeError("prepare boom")

    from energy_optimizer import service as service_module
    real_solver = service_module.optimise_modes_bounded

    async def solve(*args):
        if failure_stage == "solver":
            raise RuntimeError("solver boom")
        return await real_solver(*args)

    def reject_step(mapper, connection, target):
        raise RuntimeError("publication boom")

    monkeypatch.setattr(service, "_forecast_maps_live", forecast)
    monkeypatch.setattr(service_module, "optimise_modes_bounded", solve)
    await service.control_ev_charging(now)
    with store.session() as session:
        assert session.get(EvControlStatus, "current").planned_on is True
    if failure_stage == "publication":
        event.listen(PlanStep, "before_insert", reject_step)
    try:
        with pytest.raises(RuntimeError, match=f"{failure_stage} boom"):
            await service.run_optimise(prepare=prepare)
    finally:
        if failure_stage == "publication":
            event.remove(PlanStep, "before_insert", reject_step)
    assert not service._planning_in_progress
    with store.session() as session:
        failed = session.execute(select(Run).order_by(Run.ts.desc())).scalars().first()
        assert failed.status == "blocked"
        assert failure_stage in failed.reason
        assert json.loads(failed.safety)["planning_outcome"] == "failed"
        assert not session.execute(select(PlanStep).where(
            PlanStep.run_id == failed.run_id)).scalars().all()
        assert not session.execute(select(Forecast).where(
            Forecast.run_id == failed.run_id)).scalars().all()
    for _ in range(3):
        await service.control_ev_charging(now)
        with store.session() as session:
            assert session.get(EvControlStatus, "current").planned_on is None
    # A restarted process sees the durable failure, not the old plan.
    restarted = Service(settings, store)
    await restarted.control_ev_charging(now)
    with store.session() as session:
        assert session.get(EvControlStatus, "current").planned_on is None
    failure_stage = "none"
    now += dt.timedelta(seconds=1)
    run_id = await service.run_optimise()
    with store.session() as session:
        assert session.get(Run, run_id).status != "blocked"
        assert session.execute(select(PlanStep).where(PlanStep.run_id == run_id)).first()


async def test_planning_cancellation_releases_state_and_serializes_attempts(monkeypatch):
    store = Store(":memory:")
    store.create_all()
    service = Service(_settings(), store)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def prepare():
        calls.append("prepare")
        entered.set()
        await release.wait()

    first = asyncio.create_task(service.run_optimise(prepare=prepare))
    await asyncio.wait_for(entered.wait(), 1)
    assert service._planning_in_progress
    assert not service._battery_control_lock.locked()
    second = asyncio.create_task(service.run_optimise(prepare=prepare))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await asyncio.wait_for(second, 2)
    assert calls == ["prepare", "prepare"]
    assert not service._planning_in_progress
    assert not service._planning_lock.locked()
    with store.session() as session:
        runs = session.execute(select(Run).order_by(Run.ts)).scalars().all()
        assert len(runs) == 2
        assert "CancelledError" in runs[0].reason


async def test_active_planning_keeps_previous_current_ev_instruction(monkeypatch):
    settings = _settings().model_copy(update={"ev_control_enabled": True})
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 9, 5, 12, 5, tzinfo=dt.UTC)
    step_start = now.replace(minute=0, second=0, microsecond=0)
    service.ev_grid_connection_status = "On Grid"
    service.ev_grid_connection_sampled_at = now
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    with store.session() as session:
        session.add(_run("previous", now - dt.timedelta(minutes=1)))
        session.add(PlanStep(
            run_id="previous",
            interval_start=step_start,
            dt_hours=0.25,
            ev_planned_on=True,
        ))
        session.add(EvTelemetry(
            ts=now,
            soc_pct=40.0,
            charging_status="0",
            charging_active=True,
            switch_on=True,
            switch_changed=now - dt.timedelta(minutes=5),
            power_kw=1.8,
            fault=False,
            stale=False,
        ))

    entered = asyncio.Event()
    release = asyncio.Event()

    async def prepare():
        entered.set()
        await release.wait()

    planning = asyncio.create_task(service.run_optimise(prepare=prepare))
    await asyncio.wait_for(entered.wait(), 1)
    await service.control_ev_charging(now)
    with store.session() as session:
        control = session.get(EvControlStatus, "current")
        assert control is not None
        assert control.planned_on is True
        assert control.desired_on is True
        assert control.action == "none"

    planning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await planning
    await service.control_ev_charging(now)
    with store.session() as session:
        control = session.get(EvControlStatus, "current")
        assert control is not None
        assert control.planned_on is None


def test_zero_soc_is_not_replaced_by_the_operating_reserve() -> None:
    assert soc_pct_or_reserve(0.0, 15.0) == 0.0
    assert soc_pct_or_reserve(None, 15.0) == 15.0


def test_telemetry_coverage_requires_every_hour_in_the_bootstrap_window() -> None:
    store = Store(":memory:")
    store.create_all()
    start = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
    end = start + dt.timedelta(hours=2)

    with store.session() as session:
        for minutes in range(0, 120, 5):
            session.add(
                Telemetry(
                    ts=start + dt.timedelta(minutes=minutes),
                    soc_pct=50.0,
                    pv_kw=0.5,
                    load_kw=1.0,
                    grid_import_kw=0.5,
                    grid_export_kw=0.0,
                    batt_charge_kw=0.0,
                    batt_discharge_kw=0.0,
                    stale=False,
                )
            )
    with store.session() as session:
        assert has_complete_telemetry_coverage(session, start, end) is True

    # A 20-minute hole makes the affected hour unsuitable for settlement reconciliation.
    with store.session() as session:
        for minute in (35, 40, 45):
            session.query(Telemetry).filter_by(ts=start + dt.timedelta(minutes=minute)).delete()
    with store.session() as session:
        assert has_complete_telemetry_coverage(session, start, end) is False


def _run(run_id: str, timestamp: dt.datetime) -> Run:
    return Run(
        run_id=run_id,
        ts=timestamp,
        mode="dry_run",
        horizon_hours=24,
        known_price_hours=24,
        status="ok",
    )


def _add_complete_pv_hour(session, hour: dt.datetime, pv_kw: float = 1.0) -> None:
    for minute in range(0, 60, 5):
        session.add(
            Telemetry(
                ts=hour + dt.timedelta(minutes=minute),
                soc_pct=50.0,
                pv_kw=pv_kw,
                load_kw=1.0,
                grid_import_kw=0.0,
                grid_export_kw=0.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.0,
                stale=False,
            )
        )


@pytest.mark.parametrize(("pv_kw", "expected_ratio"), [(1.0, 1.25), (0.1, 0.5), (2.0, 1.5)])
def test_pv_calibration_uses_latest_pre_delivery_forecasts_only(
    pv_kw: float, expected_ratio: float
) -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 22, 12, tzinfo=dt.UTC)
    first_hour = now - dt.timedelta(hours=3)

    with store.session() as session:
        session.add_all(
            [
                _run("old", first_hour - dt.timedelta(hours=2)),
                _run("latest-valid", first_hour - dt.timedelta(minutes=30)),
                _run("lookahead", now + dt.timedelta(minutes=30)),
            ]
        )
        for offset in range(3):
            hour = first_hour + dt.timedelta(hours=offset)
            _add_complete_pv_hour(session, hour, pv_kw=pv_kw)
            session.add_all(
                [
                    Forecast(
                        run_id="old",
                        interval_start=hour,
                        kind="pv_raw",
                        value=0.4,
                        confidence="ok",
                    ),
                    Forecast(
                        run_id="latest-valid",
                        interval_start=hour,
                        kind="pv_raw",
                        value=0.8,
                        confidence="ok",
                    ),
                    Forecast(
                        run_id="lookahead",
                        interval_start=hour,
                        kind="pv_raw",
                        value=10.0,
                        confidence="ok",
                    ),
                ]
            )

    assert service._pv_correction_ratio(now) == pytest.approx(expected_ratio)


def test_pv_calibration_falls_back_with_insufficient_daylight_hours() -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 22, 12, tzinfo=dt.UTC)
    assert service._pv_correction_ratio(now) == 1.0

    with store.session() as session:
        session.add(_run("forecast", now - dt.timedelta(hours=4)))
        for offset in range(3):
            hour = now - dt.timedelta(hours=offset + 1)
            if offset < 2:
                _add_complete_pv_hour(session, hour)
            else:
                session.add(
                    Telemetry(
                        ts=hour + dt.timedelta(minutes=30),
                        soc_pct=50.0,
                        pv_kw=1.0,
                        load_kw=1.0,
                        grid_import_kw=0.0,
                        grid_export_kw=0.0,
                        batt_charge_kw=0.0,
                        batt_discharge_kw=0.0,
                        stale=False,
                    )
                )
            session.add(
                Forecast(
                    run_id="forecast",
                    interval_start=hour,
                    kind="pv_raw",
                    value=0.8,
                    confidence="ok",
                )
            )

    assert service._pv_correction_ratio(now) == 1.0


def test_pv_calibration_ignores_near_zero_nighttime_forecasts() -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 22, 6, tzinfo=dt.UTC)

    with store.session() as session:
        session.add(_run("forecast", now - dt.timedelta(hours=5)))
        for offset in range(3):
            hour = now - dt.timedelta(hours=offset + 1)
            _add_complete_pv_hour(session, hour, pv_kw=0.1)
            session.add(
                Forecast(
                    run_id="forecast",
                    interval_start=hour,
                    kind="pv_raw",
                    value=0.01,
                    confidence="ok",
                )
            )

    assert service._pv_correction_ratio(now) == 1.0


async def test_pv_forecast_applies_historical_correction(monkeypatch) -> None:
    settings = _settings().model_copy(
        update={
            "pv_forecast_provider": "forecast_solar",
            "pv_planes": [PvPlane(peak_kwp=7.0, tilt=35.0, azimuth=0.0)],
        }
    )
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 22, 12, tzinfo=dt.UTC)
    seen_ratio = None

    class FakePvForecaster:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def forecast(self, correction_ratio=1.0):
            nonlocal seen_ratio
            seen_ratio = correction_ratio

            class Point:
                interval_start = now
                energy_kwh = 2.0 * correction_ratio
                confidence = "ok"

            return [Point()]

    monkeypatch.setattr(service, "_pv_correction_ratio", lambda _now: 1.25)
    monkeypatch.setattr("energy_optimizer.planning.PvForecaster", FakePvForecaster)

    pv_map, confidence, correction = await service._pv_forecast_map(now, [(now, 1.0)])

    assert seen_ratio == 1.25
    assert pv_map[now] == pytest.approx(2.5)
    assert confidence == "ok"
    assert correction == 1.25


def _settings() -> Settings:
    # pv_forecast_provider="none" keeps the optimiser path fully offline (no Forecast.Solar).
    return Settings(
        db=":memory:",
        mqtt_enabled=False,
        ha_token="",
        pstryk_api_key="",
        pv_forecast_provider="none",
        pv_planes=[],
        battery_capacity_kwh=10.0,
        ev_relay_settle_seconds=0,
        ev_relay_verify_interval_seconds=1,
        ev_relay_verify_timeout_seconds=2,
        battery_max_charge_kw=5.0,
        battery_max_discharge_kw=5.0,
        battery_soc_min_pct=20.0,
        battery_soc_max_pct=98.0,
        battery_round_trip_efficiency=0.90,
        degradation_cost_pln_per_kwh=0.05,
        site_import_limit_kw=14.0,
        site_export_limit_kw=14.0,
        inverter_limit_kw=12.0,
    )


def test_optimiser_params_follow_direction_flags() -> None:
    store = Store(":memory:")
    store.create_all()
    off = Service(_settings(), store)
    off_params = off.optimiser_params()
    assert off_params.battery_hard_min_kwh == 0.0
    assert off_params.soc_min_kwh == 2.0
    assert off_params.grid_charge_enabled is False
    assert off_params.export_enabled is False

    on_store = Store(":memory:")
    on_store.create_all()
    on_settings = _settings().model_copy(
        update={
            "battery_control_grid_charge_enabled": True,
            "battery_export_enabled": True,
        }
    )
    assert on_settings.mode == "dry_run"
    assert on_settings.battery_actuation_live is False
    on_params = Service(on_settings, on_store).optimiser_params()
    assert on_params.grid_charge_enabled is True
    assert on_params.export_enabled is True
    assert on_params.minimum_action_power_kw == on_settings.battery_control_min_command_kw
    assert on_params.minimum_meter_effect_power_kw == (
        on_settings.battery_control_min_actionable_meter_effect_kw
    )
    assert on_params.fixed_activation_cost_pln == (
        on_settings.battery_control_fixed_activation_cost_pln
    )


def test_readiness_shortfall_is_exposed_without_downgrading_core_plan() -> None:
    report = SafetyReport(status=Status.OK)
    requirements = EvRequirements(
        departure_at=dt.datetime(2026, 8, 3, 7, 0, tzinfo=dt.UTC),
        minimum_slots=2,
        target_slots=2,
        minimum_shortfall_slots=7,
        target_shortfall_slots=7,
    )

    apply_ev_shortfall_warning(report, requirements, step_minutes=15)

    assert report.status == Status.OK
    assert report.warnings == [
        "EV readiness shortfall: 7 slots (105 charging minutes); "
        "availability and physical limits apply"
    ]


def test_stale_ev_telemetry_makes_relay_state_unknown() -> None:
    now = utcnow()
    live = ev_live_state(
        EvTelemetry(
            ts=now - dt.timedelta(minutes=11),
            soc_pct=40,
            charging_status="2",
            charging_active=False,
            switch_on=False,
            switch_changed=now - dt.timedelta(hours=1),
            power_kw=0,
            fault=False,
            stale=False,
        ),
        now,
    )

    assert live.switch_on is None
    assert live.switch_last_changed is None
    assert live.power_kw is None


async def test_run_optimise_produces_plan_from_load_forecast() -> None:
    """With fresh telemetry, a current-hour price and telemetry history for the load
    forecast, a run is no longer blocked and emits plan steps (regression for the
    nighttime-stale blocker + forecast wiring)."""
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)

    now = utcnow()
    floor = now.replace(minute=0, second=0, microsecond=0)
    with store.session() as session:
        for h in range(6):
            buy = 0.5 if h < 3 else 2.0
            session.add(
                Price(
                    interval_start=floor + dt.timedelta(hours=h),
                    buy_gross=buy,
                    full_price=buy,
                    sell_gross=buy * 0.5,
                    source="api",
                )
            )
        # Two days of hourly telemetry so the load forecaster has samples; the most recent
        # sample is "now" (fresh) with PV pinned at 0 (nighttime steady state).
        for h in range(48):
            session.add(
                Telemetry(
                    ts=now - dt.timedelta(hours=h),
                    soc_pct=50.0,
                    pv_kw=0.0,
                    load_kw=1.0,
                    grid_import_kw=1.0,
                    grid_export_kw=0.0,
                    batt_charge_kw=0.0,
                    batt_discharge_kw=0.0,
                    stale=False,
                )
            )

    run_id = await service.run_optimise()

    with store.session() as session:
        run = session.get(Run, run_id)
        steps = session.execute(select(PlanStep).where(PlanStep.run_id == run_id)).scalars().all()
    assert run is not None
    assert run.status != "blocked"
    assert len(steps) > 0
    assert {step.planner_mode for step in steps} == {"LOCAL_MSC"}


async def test_run_optimise_retains_history_and_persists_raw_pv(monkeypatch) -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)

    async def corrected_forecast(forecast_now, forecast_prices):
        starts = [start for start, _ in service._interval_grid(forecast_prices, forecast_now)]
        first_hour = starts[0].replace(minute=0, second=0, microsecond=0)
        load_confidence = {
            start: (
                "low_confidence"
                if start.replace(minute=0, second=0, microsecond=0) == first_hour
                else "ok"
            )
            for start in starts
        }
        return (
            {start: 0.25 for start in starts},
            {start: 0.25 for start in starts},
            "ok",
            "ok",
            0.5,
            load_confidence,
            {
                "status": "low_confidence",
                "matched_hours": 20,
                "deficient_buckets": [
                    {
                        "local_hour": first_hour.hour,
                        "weekend": False,
                        "distinct_dates": 2,
                        "required_distinct_dates": 3,
                        "affected_intervals": [starts[0].isoformat()],
                    }
                ],
            },
        )

    monkeypatch.setattr(service, "_forecast_maps_live", corrected_forecast)
    now = utcnow()
    floor = now.replace(minute=0, second=0, microsecond=0)
    with store.session() as session:
        for offset in range(4):
            session.add(
                Price(
                    interval_start=floor + dt.timedelta(hours=offset),
                    buy_gross=1.0,
                    full_price=1.0,
                    sell_gross=0.5,
                    source="api",
                )
            )
        session.add(
            Telemetry(
                ts=now,
                soc_pct=50.0,
                pv_kw=0.0,
                load_kw=1.0,
                grid_import_kw=1.0,
                grid_export_kw=0.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.0,
                stale=False,
            )
        )
        session.add_all(
            [
                Forecast(
                    run_id="recent",
                    interval_start=now - dt.timedelta(days=1),
                    kind="pv_raw",
                    value=1.0,
                    confidence="ok",
                ),
                Forecast(
                    run_id="expired",
                    interval_start=now - dt.timedelta(days=15),
                    kind="pv_raw",
                    value=1.0,
                    confidence="ok",
                ),
            ]
        )

    run_id = await service.run_optimise()

    with store.session() as session:
        recent = session.get(Forecast, ("recent", now - dt.timedelta(days=1), "pv_raw"))
        expired = session.get(Forecast, ("expired", now - dt.timedelta(days=15), "pv_raw"))
        corrected = (
            session.execute(
                select(Forecast).where(Forecast.run_id == run_id, Forecast.kind == "pv")
            )
            .scalars()
            .all()
        )
        raw = {
            row.interval_start: row.value
            for row in session.execute(
                select(Forecast).where(Forecast.run_id == run_id, Forecast.kind == "pv_raw")
            )
            .scalars()
        }
        load_rows = (
            session.execute(
                select(Forecast)
                .where(Forecast.run_id == run_id, Forecast.kind == "load")
                .order_by(Forecast.interval_start)
            )
            .scalars()
            .all()
        )
        run = session.get(Run, run_id)

    assert recent is not None
    assert expired is None
    assert corrected
    assert all(raw[row.interval_start] == pytest.approx(row.value / 0.5) for row in corrected)
    assert load_rows[0].confidence == "low_confidence"
    assert all(row.confidence == "ok" for row in load_rows[1:])
    assert run is not None
    safety = json.loads(run.safety)
    assert safety["forecast_diagnostics"]["load"]["matched_hours"] == 20


async def test_bootstrap_uses_separate_28_day_history_windows(monkeypatch) -> None:
    settings = _settings().model_copy(
        update={
            "pstryk_history_bootstrap_days": 26,
            "pstryk_meter_history_bootstrap_days": 27,
            "telemetry_history_bootstrap_days": 28,
        }
    )
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    calls: list[tuple[str, int]] = []

    async def prices(*, history_days: int) -> int:
        calls.append(("prices", history_days))
        return 0

    async def meter(*, days_back: int) -> int:
        calls.append(("meter", days_back))
        return 0

    async def telemetry(days: int) -> int:
        calls.append(("telemetry", days))
        return 0

    monkeypatch.setattr(service, "refresh_prices", prices)
    monkeypatch.setattr(service, "refresh_meter_values", meter)
    monkeypatch.setattr(service, "bootstrap_telemetry_history", telemetry)

    await service.bootstrap()

    assert calls == [("prices", 26), ("meter", 27), ("telemetry", 28)]


async def test_refresh_meter_values_persists_authoritative_billing_intervals(monkeypatch) -> None:
    settings = _settings().model_copy(update={"pstryk_api_key": "secret"})
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    # Keep the fixture inside refresh_meter_values' rolling reconciliation window.
    start = utcnow().replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=2)

    class FakePstrykClient:
        calls = 0

        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def fetch_meter_values(self, window_start, window_end, resolution="hour"):
            assert resolution == "hour"
            type(self).calls += 1
            if type(self).calls == 3:
                return []
            imported = 0.053 if type(self).calls == 1 else 0.1
            return [
                MeterFrame(
                    interval_start=start,
                    interval_end=start + dt.timedelta(hours=1),
                    import_kwh=imported,
                    export_kwh=0.149,
                    balance_kwh=-0.096,
                )
            ]

    monkeypatch.setattr("energy_optimizer.service.PstrykClient", FakePstrykClient)

    assert await service.refresh_meter_values(days_back=7) == 1
    with store.session() as session:
        row = session.get(PstrykMeterInterval, start)
    assert row is not None
    assert row.import_kwh == 0.053
    assert row.export_kwh == 0.149
    assert row.balance_kwh == -0.096
    assert row.source == "pstryk"

    assert await service.refresh_meter_values(days_back=7) == 1
    with store.session() as session:
        rows = session.execute(select(PstrykMeterInterval)).scalars().all()
    assert len(rows) == 1
    assert rows[0].import_kwh == 0.1

    assert await service.refresh_meter_values(days_back=7) == 0
    with store.session() as session:
        rows = session.execute(select(PstrykMeterInterval)).scalars().all()
    assert len(rows) == 1
    assert rows[0].import_kwh == 0.1


async def test_telemetry_bootstrap_preserves_existing_fields_when_history_is_partial(
    monkeypatch,
) -> None:
    now = dt.datetime(2026, 8, 28, 12, 30, tzinfo=dt.UTC)
    start = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
    settings = _settings().model_copy(update={"ha_token": "token"})
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    with store.session() as session:
        session.add(
            Telemetry(
                ts=start,
                soc_pct=50.0,
                pv_kw=1.0,
                load_kw=2.0,
                grid_import_kw=1.0,
                grid_export_kw=0.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.0,
                ems_mode="Maximum Self Consumption",
                stale=False,
            )
        )

    class PartialHistoryHa:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get_history(self, entity_id, history_start, history_end):
            assert history_start == start
            if entity_id == ENTITY_PV_POWER:
                return [HaState(entity_id, "1.5", start, {})]
            if entity_id in {
                ENTITY_SOC,
                ENTITY_CONSUMED_POWER,
                ENTITY_GRID_IMPORT_POWER,
                ENTITY_GRID_EXPORT_POWER,
                ENTITY_BATTERY_POWER,
            }:
                raise RuntimeError("partial recorder response")
            raise AssertionError(entity_id)

    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    monkeypatch.setattr("energy_optimizer.service.HaClient", PartialHistoryHa)

    assert await service.bootstrap_telemetry_history(1) > 0

    with store.session() as session:
        existing = session.get(Telemetry, start)
        partial = session.get(Telemetry, start + dt.timedelta(minutes=5))
    assert existing is not None
    assert existing.pv_kw == 1.5
    assert existing.load_kw == 2.0
    assert existing.batt_charge_kw == 0.0
    assert existing.ems_mode == "Maximum Self Consumption"
    assert existing.stale is False
    assert partial is not None
    assert partial.pv_kw == 1.5
    assert partial.load_kw is None
    assert partial.stale is True


def test_pstryk_meter_reconciles_load_history_used_for_forecasting() -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    hour = utcnow().replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
    with store.session() as session:
        for minute in (0, 15, 30, 45):
            session.add(EvTelemetry(ts=hour + dt.timedelta(minutes=minute), power_kw=0,
                                    stale=False))
            session.add(
                Telemetry(
                    ts=hour + dt.timedelta(minutes=minute),
                    soc_pct=50.0,
                    pv_kw=2.0,
                    load_kw=None,  # load derives from the Pstryk-settled energy balance
                    grid_import_kw=0.0,
                    grid_export_kw=0.0,
                    batt_charge_kw=0.4,
                    batt_discharge_kw=0.5,
                    stale=False,
                )
            )
        session.add(
            PstrykMeterInterval(
                interval_start=hour,
                interval_end=hour + dt.timedelta(hours=1),
                import_kwh=0.1,
                export_kwh=0.2,
                balance_kwh=-0.1,
                source="pstryk",
            )
        )

    samples = service._load_samples(utcnow())

    assert len(samples) == 1
    # load = PV + import + battery discharge - export - battery charge
    assert samples[0].load_kw == pytest.approx(2.0)


def test_load_history_has_no_sigen_fallback_without_pstryk_meter() -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    hour = utcnow().replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
    with store.session() as session:
        session.add(
            Telemetry(
                ts=hour,
                soc_pct=50.0,
                pv_kw=0.0,
                load_kw=None,
                grid_import_kw=9.0,
                grid_export_kw=0.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.0,
                stale=False,
            )
        )

    assert service._load_samples(utcnow()) == []


def test_load_forecast_diagnostics_identify_deficient_bucket_and_coverage() -> None:
    settings = _settings()
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 22, 12, 30, tzinfo=dt.UTC)
    target = now.replace(minute=45)

    load_map, confidence, point_confidence, diagnostics = service._load_forecast_map(
        now, [(target, 0.25)]
    )

    assert load_map == {}
    assert confidence == "low_confidence"
    assert point_confidence == {target: "low_confidence"}
    assert diagnostics["expected_completed_hours"] == 28 * 24
    assert diagnostics["matched_hours"] == 0
    assert diagnostics["rejected_hours"]["incomplete_telemetry"] == 28 * 24
    assert diagnostics["low_confidence_points"] == 1
    bucket = diagnostics["deficient_buckets"][0]
    assert bucket["distinct_dates"] == 0
    assert bucket["required_distinct_dates"] == 3
    assert bucket["affected_intervals"] == [target.isoformat()]


def test_hourly_from_map_sums_substeps_into_hours() -> None:
    base = dt.datetime(2026, 7, 13, 10, 0, tzinfo=dt.UTC)
    values = {
        base: 0.25,
        base + dt.timedelta(minutes=15): 0.25,
        base + dt.timedelta(minutes=30): 0.25,
        base + dt.timedelta(minutes=45): 0.25,
        base + dt.timedelta(hours=1): 1.0,
    }
    hourly = hourly_from_map(values)
    assert hourly[base] == 1.0
    assert hourly[base + dt.timedelta(hours=1)] == 1.0


def test_regular_state_samples_holds_recorder_values_at_five_minute_steps() -> None:
    hour = dt.datetime(2026, 7, 13, 9, 0, tzinfo=dt.UTC)

    def state(minute: int, value: str) -> HaState:
        return HaState(
            entity_id="sensor.x",
            state=value,
            last_updated=hour + dt.timedelta(minutes=minute),
            attributes={},
        )

    samples = regular_state_samples(
        [state(0, "2.0"), state(30, "4.0"), state(45, "unknown")],
        hour,
        hour + dt.timedelta(hours=1),
    )
    assert len(samples) == 9
    assert samples[hour + dt.timedelta(minutes=25)] == 2.0
    assert samples[hour + dt.timedelta(minutes=40)] == 4.0
    assert hour + dt.timedelta(minutes=45) not in samples


def test_ev_fault_status_fails_closed_for_unavailable_protection_sensor() -> None:
    now = utcnow()
    off = HaState("binary_sensor.guard", "off", now, {})
    unavailable = HaState("binary_sensor.guard", "unavailable", now, {})

    assert ev_fault_status([off, off]) == (False, False)
    assert ev_fault_status([off, unavailable]) == (True, True)
    assert ev_fault_status([off, None]) == (True, True)


async def test_collect_ev_telemetry_persists_vehicle_and_charger_state(monkeypatch) -> None:
    settings = _settings().model_copy(
        update={
            "ha_token": "token",
            "ev_control_enabled": True,
        }
    )
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = utcnow()

    class FakeHaClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def get_states(self, entity_ids):
            values = {
                settings.ev_soc_entity: "62",
                settings.ev_charging_status_entity: "2",
                settings.ev_charging_active_entity: "off",
                settings.ev_charge_to_100_entity: "on",
                settings.ev_switch_entity: "on",
                settings.ev_power_entity: "1800",
                settings.ev_grid_connection_entity: "On Grid",
                **{entity_id: "off" for entity_id in settings.ev_fault_entities},
            }
            return {
                entity_id: HaState(entity_id, values[entity_id], now, {})
                for entity_id in entity_ids
            }

    monkeypatch.setattr("energy_optimizer.service.HaClient", FakeHaClient)

    await service.collect_ev_telemetry()

    with store.session() as session:
        row = session.execute(select(EvTelemetry).order_by(EvTelemetry.ts.desc())).scalar_one()
    assert row.soc_pct == 62.0
    assert row.charging_status == "2"
    assert row.switch_on is True
    assert row.power_kw == 1.8
    assert row.fault is False
    assert service.ev_charge_to_100_active is True
    assert service.ev_grid_connection_status == "On Grid"
    assert service.ev_grid_connection_sampled_at is not None


async def test_run_optimise_excludes_shadow_vehicle_slots_while_relay_control_is_disabled(
    monkeypatch,
) -> None:
    settings = _settings().model_copy(
        update={
            "ev_control_enabled": False,
            "ev_minimum_target_soc_pct": 100.0,
            "ev_charge_power_kw": 1.8,
            "ev_capacity_kwh": 10.9,
            "ev_charge_efficiency": 0.9,
        }
    )
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)

    async def forecast_with_surplus(forecast_now, forecast_prices):
        starts = [start for start, _ in service._interval_grid(forecast_prices, forecast_now)]
        return (
            {start: 1.0 for start in starts},
            {start: 0.1 for start in starts},
            "ok",
            "ok",
            1.0,
            {start: "ok" for start in starts},
            {"status": "ok", "matched_hours": 100, "deficient_buckets": []},
        )

    monkeypatch.setattr(service, "_forecast_maps_live", forecast_with_surplus)
    now = utcnow()
    floor = now.replace(minute=0, second=0, microsecond=0)
    with store.session() as session:
        for h in range(8):
            session.add(
                Price(
                    interval_start=floor + dt.timedelta(hours=h),
                    buy_gross=0.5 if h >= 2 else 2.0,
                    full_price=0.5 if h >= 2 else 2.0,
                    sell_gross=0.2,
                    source="api",
                )
            )
        for h in range(48):
            session.add(
                Telemetry(
                    ts=now - dt.timedelta(hours=h),
                    soc_pct=50.0,
                    pv_kw=0.0,
                    load_kw=1.0,
                    grid_import_kw=1.0,
                    grid_export_kw=0.0,
                    batt_charge_kw=0.0,
                    batt_discharge_kw=0.0,
                    stale=False,
                )
            )
        session.add(
            EvTelemetry(
                ts=now,
                soc_pct=90.0,
                charging_status="2",
                charging_active=False,
                switch_on=False,
                switch_changed=now - dt.timedelta(minutes=30),
                power_kw=0.0,
                fault=False,
                stale=False,
            )
        )

    run_id = await service.run_optimise()

    with store.session() as session:
        ev_steps = (
            session.execute(select(PlanStep).where(PlanStep.run_id == run_id)).scalars().all()
        )
    assert sum(step.ev_charge_kwh for step in ev_steps) == 0
    assert not any(step.ev_planned_on for step in ev_steps)


@pytest.mark.parametrize(
    (
        "verification_states",
        "turn_on_raises",
        "on_readback_raises",
        "ha_token",
        "context_raises",
        "force_off",
        "expected_readbacks",
        "expected_desired_on",
        "reason_fragment",
    ),
    [
        (["on"], False, False, "token", False, False, 1, True, "selected current charging slot"),
        (
            ["off", "on"],
            False,
            False,
            "token",
            False,
            False,
            2,
            True,
            "selected current charging slot",
        ),
        (
            ["off", "off", "off", "off"],
            False,
            False,
            "token",
            False,
            False,
            4,
            False,
            "forced OFF confirmed",
        ),
        (["off"], True, False, "token", False, False, 1, False, "forced OFF confirmed"),
        (
            ["off", "off", "off"],
            False,
            True,
            "token",
            False,
            False,
            4,
            False,
            "forced OFF confirmed",
        ),
        ([], False, False, None, False, False, 0, False, "credential unavailable"),
        ([], False, False, "token", True, False, 0, False, "control channel unavailable"),
        (["off"], False, False, "token", False, True, 1, False, "pipeline failure"),
    ],
)
async def test_control_ev_charging_verifies_shelly_actuation_and_fails_safe(
    monkeypatch,
    verification_states,
    turn_on_raises,
    on_readback_raises,
    ha_token,
    context_raises,
    force_off,
    expected_readbacks,
    expected_desired_on,
    reason_fragment,
) -> None:
    settings = _settings().model_copy(update={"ha_token": ha_token, "ev_control_enabled": True})
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = utcnow()
    service.ev_grid_connection_status = "On Grid"
    service.ev_grid_connection_sampled_at = now
    step_start = now.replace(
        minute=(now.minute // settings.step_minutes) * settings.step_minutes,
        second=0,
        microsecond=0,
    )
    with store.session() as session:
        session.add(
            Run(
                run_id="ev-run",
                ts=now,
                mode="dry_run",
                horizon_hours=48,
                known_price_hours=24,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="ev-run",
                interval_start=step_start,
                dt_hours=settings.step_hours,
                ev_charge_kwh=settings.ev_charge_power_kw * settings.step_hours,
                ev_planned_on=True,
            )
        )
        session.add(
            EvTelemetry(
                ts=now,
                soc_pct=40.0,
                charging_status="2",
                charging_active=False,
                switch_on=False,
                switch_changed=now - dt.timedelta(minutes=30),
                power_kw=0.0,
                fault=False,
                stale=False,
            )
        )

    calls: list[tuple] = []

    class FakeHaClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            if context_raises:
                raise RuntimeError("HA client unavailable")
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def call_service(self, domain, action, data) -> None:
            calls.append((domain, action, data))
            if action == "turn_on" and turn_on_raises:
                raise RuntimeError("ambiguous turn_on timeout")

        async def get_state(self, entity_id):
            calls.append(("get_state", entity_id))
            if nonlocal_on_readback_raises[0]:
                nonlocal_on_readback_raises[0] = False
                raise RuntimeError("ambiguous readback timeout")
            return HaState(entity_id, verification_states.pop(0), now, {}, last_changed=now)

    nonlocal_on_readback_raises = [on_readback_raises]
    monkeypatch.setattr("energy_optimizer.service.HaClient", FakeHaClient)
    monkeypatch.setattr("energy_optimizer.service.asyncio.sleep", _no_sleep)

    await service.control_ev_charging(now=now, force_off=force_off)

    expected_calls: list[tuple] = []
    if ha_token and not context_raises and force_off:
        expected_calls.append(("switch", "turn_off", {"entity_id": settings.ev_switch_entity}))
    elif ha_token and not context_raises:
        expected_calls.append(("switch", "turn_on", {"entity_id": settings.ev_switch_entity}))
        normal_readbacks = 0 if turn_on_raises else expected_readbacks
        if not expected_desired_on:
            normal_readbacks = max(0, normal_readbacks - 1)
        expected_calls.extend([("get_state", settings.ev_switch_entity)] * normal_readbacks)
        if not expected_desired_on:
            expected_calls.append(("switch", "turn_off", {"entity_id": settings.ev_switch_entity}))
    expected_calls.extend(
        [("get_state", settings.ev_switch_entity)]
        * (expected_readbacks - sum(call[0] == "get_state" for call in expected_calls))
    )
    assert calls == expected_calls
    with store.session() as session:
        control = session.get(EvControlStatus, "current")
    assert control is not None
    assert control.desired_on is expected_desired_on
    assert control.action == ("turn_on" if expected_desired_on else "turn_off")
    assert reason_fragment in control.reason


async def test_full_charge_override_waits_for_an_integrated_plan(monkeypatch) -> None:
    settings = _settings().model_copy(update={"ha_token": "token", "ev_control_enabled": True})
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    service.ev_charge_to_100_active = True
    now = utcnow()
    service.ev_grid_connection_status = "On Grid"
    service.ev_grid_connection_sampled_at = now
    step_start = now.replace(
        minute=(now.minute // settings.step_minutes) * settings.step_minutes,
        second=0,
        microsecond=0,
    )
    with store.session() as session:
        session.add(
            Run(
                run_id="deferred-run",
                ts=now,
                mode="dry_run",
                horizon_hours=48,
                known_price_hours=24,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="deferred-run",
                interval_start=step_start,
                dt_hours=settings.step_hours,
                ev_charge_kwh=0.0,
                ev_planned_on=False,
            )
        )
        session.add(
            EvTelemetry(
                ts=now,
                soc_pct=83.0,
                charging_status="2",
                charging_active=False,
                switch_on=False,
                switch_changed=now - dt.timedelta(minutes=30),
                power_kw=0.0,
                fault=False,
                stale=False,
            )
        )

    calls: list[tuple] = []

    class FakeHaClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def call_service(self, domain, action, data) -> None:
            calls.append((domain, action, data))

        async def get_state(self, entity_id):
            calls.append(("get_state", entity_id))
            return HaState(entity_id, "on", now, {}, last_changed=now)

    monkeypatch.setattr("energy_optimizer.service.HaClient", FakeHaClient)
    monkeypatch.setattr("energy_optimizer.service.asyncio.sleep", _no_sleep)

    await service.control_ev_charging(now=now)

    assert calls == []
    with store.session() as session:
        step = session.execute(select(PlanStep)).scalar_one()
        step.ev_planned_on = True
        step.ev_charge_kwh = settings.ev_charge_power_kw * settings.step_hours
    await service.control_ev_charging(now=now)

    assert calls == [
        ("switch", "turn_on", {"entity_id": settings.ev_switch_entity}),
        ("get_state", settings.ev_switch_entity),
    ]
    with store.session() as session:
        control = session.get(EvControlStatus, "current")
    assert control is not None
    assert control.desired_on is True
    assert "immediate charging override" in control.reason


async def test_off_grid_interlock_bypasses_on_plan_and_override_to_force_relay_off(
    monkeypatch,
) -> None:
    settings = _settings().model_copy(update={"ha_token": "token", "ev_control_enabled": True})
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    service.ev_charge_to_100_active = True
    now = utcnow()
    service.ev_grid_connection_status = "Off Grid (Auto)"
    service.ev_grid_connection_sampled_at = now
    step_start = now.replace(
        minute=(now.minute // settings.step_minutes) * settings.step_minutes,
        second=0,
        microsecond=0,
    )
    with store.session() as session:
        session.add(
            Run(
                run_id="off-grid-run",
                ts=now,
                mode="control",
                horizon_hours=48,
                known_price_hours=24,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="off-grid-run",
                interval_start=step_start,
                dt_hours=settings.step_hours,
                ev_charge_kwh=settings.ev_charge_power_kw * settings.step_hours,
                ev_planned_on=True,
            )
        )
        session.add(
            EvTelemetry(
                ts=now,
                soc_pct=40.0,
                charging_status="2",
                charging_active=True,
                switch_on=True,
                switch_changed=now - dt.timedelta(minutes=30),
                power_kw=1.8,
                fault=False,
                stale=False,
            )
        )

    calls: list[tuple] = []

    class FakeHaClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def call_service(self, domain, action, data) -> None:
            calls.append((domain, action, data))

        async def get_state(self, entity_id):
            calls.append(("get_state", entity_id))
            return HaState(entity_id, "off", now, {}, last_changed=now)

    monkeypatch.setattr("energy_optimizer.service.HaClient", FakeHaClient)
    monkeypatch.setattr("energy_optimizer.service.asyncio.sleep", _no_sleep)

    await service.control_ev_charging(now=now)

    assert calls == [
        ("switch", "turn_off", {"entity_id": settings.ev_switch_entity}),
        ("get_state", settings.ev_switch_entity),
    ]
    with store.session() as session:
        control = session.get(EvControlStatus, "current")
    assert control is not None
    assert control.desired_on is False
    assert "grid connection" in control.reason


async def test_relay_waits_for_settle_period_then_polls_until_confirmation(monkeypatch) -> None:
    now = utcnow()
    sleeps: list[float] = []
    calls: list[tuple] = []
    states = ["off", "on"]

    class FakeHaClient:
        async def call_service(self, domain, action, data) -> None:
            calls.append((domain, action, data))

        async def get_state(self, entity_id):
            calls.append(("get_state", entity_id))
            return HaState(entity_id, states.pop(0), now, {}, last_changed=now)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("energy_optimizer.service.asyncio.sleep", fake_sleep)
    decision = EvControlDecision(True, "turn_on", "forecast-backed opportunistic charging")

    result = await apply_ev_relay_decision(
        FakeHaClient(),
        "switch.garage",
        decision,
        settle_seconds=5.0,
        verify_interval_seconds=2.0,
        verify_timeout_seconds=30.0,
    )

    assert result == decision
    assert sleeps == [5.0, 2.0]
    assert calls == [
        ("switch", "turn_on", {"entity_id": "switch.garage"}),
        ("get_state", "switch.garage"),
        ("get_state", "switch.garage"),
    ]


def test_confirmed_fallback_off_suppresses_relay_retry_during_backoff() -> None:
    now = utcnow()
    previous = EvControlStatus(
        key="current",
        ts=now - dt.timedelta(minutes=10),
        desired_on=False,
        planned_on=True,
        action="turn_off",
        reason="CRITICAL: turn_on verification failed; forced OFF confirmed",
    )
    candidate = EvControlDecision(True, "turn_on", "optimiser selected current charging slot")

    decision = relay_failure_backoff_decision(candidate, previous, now, 30)

    assert decision.desired_on is False
    assert decision.action == "none"
    assert "relay retry backoff" in decision.reason
    assert "20 minutes" in decision.reason


def test_unconfirmed_fallback_keeps_requesting_fail_safe_off_during_backoff() -> None:
    now = utcnow()
    previous = EvControlStatus(
        key="current",
        ts=now - dt.timedelta(minutes=10),
        desired_on=False,
        planned_on=True,
        action="turn_off",
        reason="CRITICAL: turn_on verification failed; forced OFF could not be confirmed",
    )
    candidate = EvControlDecision(True, "turn_on", "optimiser selected current charging slot")

    decision = relay_failure_backoff_decision(candidate, previous, now, 30)

    assert decision.desired_on is False
    assert decision.action == "turn_off"
    assert "physical OFF remains unconfirmed" in decision.reason
