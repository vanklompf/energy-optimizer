from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from energy_optimizer.action_domain import ActionKind, ActionSpec
from energy_optimizer.action_store import create_for_interval, record_authorization, record_outcome
from energy_optimizer.config import Settings
from energy_optimizer.store import (
    BatteryCommandEvent,
    ControllerStateRow,
    EvControlStatus,
    EvTelemetry,
    OperationalEvent,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    Telemetry,
)
from energy_optimizer.web import create_app
from energy_optimizer.web.serializers import _ev_control_dict


@pytest.fixture
def client(settings: Settings) -> TestClient:
    app = create_app(settings, run_scheduler=False)
    with TestClient(app) as c:
        yield c


def test_healthz(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


@pytest.mark.parametrize(
    ("path", "status", "body"),
    [
        ("/%2e%2e/static-private/secret.txt", 404, '{"detail":"Not Found"}'),
        ("/%2e%2e/static-private/missing.txt", 404, '{"detail":"Not Found"}'),
        ("/linked.txt", 404, '{"detail":"Not Found"}'),
        ("/public.txt", 200, "public file"),
        ("/assets/app.js", 200, "static asset"),
        ("/", 200, "<html>SPA</html>"),
        ("/dashboard/history", 200, "<html>SPA</html>"),
    ],
)
def test_spa_path_containment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    path: str,
    status: int,
    body: str,
) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (static / "public.txt").write_text("public file", encoding="utf-8")
    (static / "assets" / "app.js").write_text("static asset", encoding="utf-8")
    outside = tmp_path / "static-private"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("private secret", encoding="utf-8")
    (static / "linked.txt").symlink_to(secret)
    monkeypatch.setattr("energy_optimizer.web.app.STATIC_DIR", static)
    app = create_app(settings, run_scheduler=False)

    with TestClient(app) as client:
        response = client.get(path)

    assert response.status_code == status
    assert response.text == body


@pytest.mark.parametrize(("hour", "target"), [(8, 85), (9, 40), (17, 40), (18, 85)])
def test_ev_status_exposes_separate_targets_and_current_readiness(hour, target) -> None:
    settings = Settings(tz="UTC", ev_morning_target_soc_pct=85, ev_minimum_target_soc_pct=40)
    control = _ev_control_dict(None, settings, now=dt.datetime(2026, 8, 3, hour, tzinfo=dt.UTC))
    assert control["morning_target_soc_pct"] == 85
    assert control["minimum_target_soc_pct"] == 40
    assert control["readiness_target_soc_pct"] == target


def test_status_empty(client: TestClient) -> None:
    resp = client.get("/api/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "dry_run"
    assert body["control_enabled"] is False
    assert body["telemetry"] is None
    assert body["ev"] is None
    assert body["ev_control"]["enabled"] is False
    assert body["ev_control"]["relay_settle_seconds"] == 5.0
    assert body["ev_control"]["relay_verify_timeout_seconds"] == 30.0
    assert body["ev_control"]["relay_failure_backoff_minutes"] == 30
    assert body["ev_control"]["opportunistic_grid_allowed"] is True
    assert body["ev_control"]["readiness_start_hour"] == 9
    assert body["ev_control"]["readiness_end_hour"] == 18
    assert body["ev_control"]["morning_target_soc_pct"] == 100
    assert body["ev_control"]["minimum_target_soc_pct"] == 50
    assert body["ev_control"]["forecast_surplus_factor"] == 0.8
    assert body["ev_control"]["battery_reserve_pct"] == 15.0
    assert body["ev_control"]["battery_hard_floor_pct"] == 0.0
    assert "above reserve" in body["ev_control"]["policy_explanation"]
    assert body["billing_meter"] is None
    assert body["capabilities"]["state"] == "fallback"
    assert body["capabilities"]["effective"]["grid_import_limit_kw"] == 14.0
    assert body["capabilities"]["control_blockers"] == []
    bc = body["battery_control"]
    assert bc["mode"] == "dry_run"
    assert bc["battery_control_enabled"] is False
    assert bc["charge_strategy"] == "legacy_grid_first"
    assert bc["pv_first_verified"] is False
    assert bc["pv_first_night_verified"] is False
    assert bc["effective_state"] == "DRY_RUN"
    assert bc["steady_state"] == "LOCAL_MSC"
    assert bc["active_action"] is None
    assert bc["watchdog_healthy"] is False
    assert bc["watchdog_reason"] == "watchdog_unobserved"
    assert bc["watchdog_observed_at"] is None
    assert bc["watchdog_age_seconds"] is None
    assert bc["watchdog_stale"] is True
    assert body["planning_in_progress"] is False
    assert bc["mqtt_configured"] is False
    assert bc["mqtt_connected"] is False
    assert bc["mqtt_heartbeat_published"] is False


def test_status_exposes_failed_preparation_without_old_steps(client):
    async def fail():
        raise RuntimeError("forecast unavailable")

    async def attempt():
        with pytest.raises(RuntimeError, match="forecast unavailable"):
            await client.app.state.service.run_optimise(prepare=fail)

    client.portal.call(attempt)
    status = client.get("/api/status").json()
    assert status["planning_in_progress"] is False
    assert status["last_run"]["status"] == "blocked"
    assert status["last_run"]["safety"]["planning_outcome"] == "failed"
    assert "forecast unavailable" in status["last_run"]["reason"]
    assert client.get("/api/plan").json()["steps"] == []


def test_status_distinguishes_recovery_history_from_current_failure(client):
    from energy_optimizer.control_store import ensure_controller_state
    from energy_optimizer.store import BatteryCommandEvent

    now = dt.datetime.now(dt.UTC)
    with client.app.state.store.session() as session:
        state = ensure_controller_state(session)
        state.state = "LOCAL_MSC"
        state.last_fallback_at = now
        state.last_fallback_verified = True
        session.add(BatteryCommandEvent(
            event_id="failed-restore", action_id=None, created_at=now - dt.timedelta(seconds=30),
            phase="RESTORE", observed_state="RECOVERY_REQUIRED", error_code="neutral_timeout",
            physical_json=json.dumps({"verified": False}),
        ))
        session.add(BatteryCommandEvent(
            event_id="verified-restore", action_id=None, created_at=now,
            phase="RESTORE", observed_state="LOCAL_MSC",
            physical_json=json.dumps({"verified": True}),
        ))
    recovered = client.get("/api/status").json()["battery_control"]
    assert recovered["current_failure"] is None
    assert recovered["latest_verified_recovery"]["event_id"] == "verified-restore"
    with client.app.state.store.session() as session:
        state = session.get(ControllerStateRow, "current")
        state.state = "RECOVERY_REQUIRED"
        state.last_fallback_verified = False
        session.add(BatteryCommandEvent(
            event_id="new-failure", action_id=None, created_at=now + dt.timedelta(seconds=1),
            phase="RESTORE", observed_state="RECOVERY_REQUIRED", error_code="local_unverified",
            physical_json=json.dumps({"verified": False}),
        ))
    failed = client.get("/api/status").json()["battery_control"]
    assert failed["current_failure"]["reason"] == "local_unverified"
    assert failed["latest_verified_recovery"]["event_id"] == "verified-restore"


def test_run_projection_marks_live_checks_not_evaluated():
    from energy_optimizer.web.serializers import _run_dict

    raw = json.dumps({"control_blockers": ["lease_not_held", "watchdog_unhealthy"]})
    row = Run(run_id="planning", ts=dt.datetime.now(dt.UTC), safety=raw)
    projected = _run_dict(row)["safety"]
    assert projected["authorization_context"] == "planning_only"
    assert projected["live_authorization"]["state"] == "not_evaluated"
    assert projected["control_blockers"] == ["lease_not_held", "watchdog_unhealthy"]
    assert row.safety == raw


def test_status_provider_operations_and_actual_cached_coverage_are_independent(client):
    from energy_optimizer.diagnostics import provider_result

    now = dt.datetime.now(dt.UTC)
    floor = now.replace(minute=0, second=0, microsecond=0)
    store = client.app.state.store
    provider_result(store, "pstryk_prices", coverage=[floor.isoformat()], now=now)
    provider_result(store, "pstryk_prices", error="http_503", now=now)
    provider_result(store, "pstryk_meter", error="http_503", now=now)
    with store.session() as session:
        for i in range(3):
            session.add(Price(interval_start=floor + dt.timedelta(hours=i), buy_gross=1,
                              sell_gross=0, source="api"))
    client.app.state.settings.optimise_min_price_hours = 3
    prices = client.get("/api/status").json()["providers"]["pstryk_prices"]
    assert prices["refresh_state"] == "failed"
    assert prices["planning_coverage"]["minimum_covered"]
    assert prices["planning_coverage"]["contiguous_hours"] == 3
    assert not prices["planning_coverage"]["complete"]
    provider_result(store, "pstryk_prices", coverage=[], now=now)
    providers = client.get("/api/status").json()["providers"]
    assert providers["pstryk_prices"]["refresh_state"] == "succeeded"
    assert providers["pstryk_meter"]["refresh_state"] == "failed"


@pytest.mark.parametrize(
    "age,original_stale,expected", [(0, False, False), (0, True, True), (601, False, True)]
)
def test_status_telemetry_freshness(client, age, original_stale, expected):
    timestamp = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age)
    with client.app.state.store.session() as session:
        session.add(Telemetry(ts=timestamp, soc_pct=42, stale=original_stale))
        session.add(EvTelemetry(ts=timestamp, soc_pct=63, stale=original_stale))
    body = client.get("/api/status").json()
    for key in ("telemetry", "ev"):
        sample = body[key]
        assert sample["stale"] is expected
        assert sample["age_seconds"] >= age
        assert dt.datetime.fromisoformat(sample["ts"]) == timestamp
    assert body["telemetry"]["max_age_seconds"] == (
        client.app.state.settings.battery_control_max_telemetry_age_seconds
    )
    assert body["ev"]["max_age_seconds"] == 600


def test_serializer_freshness_policy_boundary(settings):
    from energy_optimizer.web.serializers import _ev_dict, _telemetry_dict

    now = dt.datetime(2026, 9, 5, tzinfo=dt.UTC)
    settings.battery_control_max_telemetry_age_seconds = 37
    for model, serialize, limit in (
        (Telemetry, _telemetry_dict, 37), (EvTelemetry, _ev_dict, 600)
    ):
        # SQLite returns naive timestamps; serialize them as UTC without changing them.
        row = model(ts=(now - dt.timedelta(seconds=limit)).replace(tzinfo=None), stale=False)
        assert serialize(row, settings, now)["stale"] is False
        assert serialize(row, settings, now + dt.timedelta(microseconds=1))["stale"] is True
        assert row.stale is False


@pytest.mark.parametrize("age,healthy", [(0, True), (0, False), (601, True)])
def test_status_uses_only_cached_watchdog(client, monkeypatch, age, healthy):
    service = client.app.state.service

    async def forbidden(*args, **kwargs):
        pytest.fail("status must not call HA or refresh watchdog authorization")

    monkeypatch.setattr(service, "_watchdog_health", forbidden)
    observed_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age)
    service._watchdog_observation = (
        observed_at, (healthy, "ok" if healthy else "watchdog_not_ready")
    )
    body = client.get("/api/status").json()["battery_control"]
    stale = age > client.app.state.settings.battery_control_heartbeat_expiry_seconds
    assert body["watchdog_healthy"] is (healthy and not stale)
    assert body["watchdog_stale"] is stale
    assert body["watchdog_observed_at"] == observed_at.isoformat()
    assert body["watchdog_age_seconds"] >= age
    assert body["watchdog_reason"] == (
        "watchdog_observation_stale" if stale else "ok" if healthy else "watchdog_not_ready"
    )


def test_status_unobserved_watchdog_never_contacts_ha(client, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("unobserved watchdog must not trigger a request")

    monkeypatch.setattr(client.app.state.service, "_watchdog_health", forbidden)
    assert client.get("/api/status").json()["battery_control"]["watchdog_stale"] is True


def test_status_exposes_run_safety_and_forecast_diagnostics(client: TestClient) -> None:
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC)
    safety = {
        "status": "low_confidence",
        "blockers": [],
        "warnings": ["missing load forecast; recommendation is low-confidence"],
        "forecast_diagnostics": {
            "load": {
                "status": "low_confidence",
                "matched_hours": 42,
                "deficient_buckets": [
                    {
                        "local_hour": 23,
                        "weekend": True,
                        "distinct_dates": 2,
                        "required_distinct_dates": 3,
                        "affected_intervals": [now.isoformat()],
                    }
                ],
            }
        },
    }
    with store.session() as session:
        session.add(
            Run(
                run_id="diagnostic-run",
                ts=now,
                mode="dry_run",
                horizon_hours=24,
                known_price_hours=24,
                status="low_confidence",
                safety=json.dumps(safety),
                solver_name="PULP_CBC_CMD",
                termination_status="time_limit",
                solution_status="Solution Found",
                solver_version="2.10.3",
                configured_time_limit_seconds=60.0,
                incumbent_objective_pln=1.25,
                best_bound_pln=1.0,
                gap=0.2,
            )
        )

    run = client.get("/api/status").json()["last_run"]

    assert {key: run["safety"][key] for key in safety} == safety
    assert run["safety"]["authorization_context"] == "planning_only"
    assert run["solver_name"] == "PULP_CBC_CMD"
    assert run["termination_status"] == "time_limit"
    assert run["solution_status"] == "Solution Found"
    assert run["solver_version"] == "2.10.3"
    assert run["configured_time_limit_seconds"] == 60.0
    assert run["incumbent_objective_pln"] == 1.25
    assert run["best_bound_pln"] == 1.0
    assert run["gap"] == 0.2


def test_status_reports_expired_lockout_as_cleared(client: TestClient) -> None:
    """Backoff lockouts expire automatically; they are not sticky after lockout_until."""
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC)
    client.get("/api/status")
    with store.session() as session:
        state = session.get(ControllerStateRow, "current")
        assert state is not None
        state.state = "LOCKOUT"
        state.lockout_reason = "fallback_unverified"
        state.lockout_until = now - dt.timedelta(seconds=1)

    body = client.get("/api/status").json()["battery_control"]

    assert body["lockout"]["active"] is False
    assert body["effective_state"] != "LOCKOUT"


def test_status_reports_recovery_required_as_active_lockout(client: TestClient) -> None:
    store = client.app.state.store
    client.get("/api/status")
    with store.session() as session:
        state = session.get(ControllerStateRow, "current")
        assert state is not None
        state.state = "RECOVERY_REQUIRED"
        state.lockout_reason = "local_restore_unverified"

    body = client.get("/api/status").json()["battery_control"]

    assert body["effective_state"] == "RECOVERY_REQUIRED"
    assert body["lockout"]["active"] is True

def test_control_actions_history_is_read_only(client: TestClient) -> None:
    store = client.app.state.store
    with store.session() as session:
        now = dt.datetime.now(tz=dt.UTC)
        action, _ = create_for_interval(
            session,
            ActionSpec(
                interval_start=now.replace(minute=0, second=0, microsecond=0),
                interval_end=now.replace(minute=0, second=0, microsecond=0)
                + dt.timedelta(minutes=15),
                source_run_id="run-1",
                kind=ActionKind.GRID_CHARGE,
                requested_power_kw=2.0,
                target_energy_kwh=0.5,
                cutoff_soc_pct=100.0,
            ),
        )
        record_authorization(
            session,
            action.action_id,
            intent={"direction": "CHARGE", "evidence": {"would_authorize": False}},
            allowed=False,
            blockers=["mode_not_control", "battery_control_disabled"],
        )
        record_outcome(
            session,
            action.action_id,
            phase="CANCEL",
            observed_state="LOCAL_MSC",
            physical={"verified": True, "ha_writes": 0},
            error_code="mode_not_control,battery_control_disabled",
        )

    resp = client.get("/api/control/actions")
    assert resp.status_code == 200
    actions = resp.json()["actions"]
    assert actions[0]["command_id"] == action.action_id
    assert actions[0]["result"] == "queued"
    assert actions[0]["observed_state"] == "LOCAL_MSC"
    assert actions[0]["physical_verification"] == {"verified": True, "ha_writes": 0}
    assert actions[0]["kind"] == "GRID_CHARGE"
    # Actuation is deployment configuration; stopping the container is the override.
    assert client.post("/api/control/actuation", json={"enabled": False}).status_code == 405
    assert client.post("/api/control/lockout/clear").status_code == 405


@pytest.mark.parametrize("path", ["manual-charge", "manual-command", "reentry"])
def test_manual_control_endpoints_are_not_exposed(client: TestClient, path: str) -> None:
    assert client.post(f"/api/control/{path}", json={}).status_code == 405


def test_status_adapts_controller_active_action_lifecycle(client: TestClient) -> None:
    def active_action_status(now: dt.datetime) -> dict[str, object]:
        return {
            "action_id": "action-1",
            "kind": "GRID_CHARGE",
            "status": "ACTIVE",
            "requested_power_kw": 2.0,
            "interval_start": now.isoformat(),
        }

    client.app.state.service.active_action_status = active_action_status

    action = client.get("/api/status").json()["battery_control"]["active_action"]

    assert action["action_id"] == "action-1"
    assert action["kind"] == "GRID_CHARGE"
    assert action["status"] == "ACTIVE"


def test_status_exposes_latest_pstryk_billing_interval(client: TestClient) -> None:
    store = client.app.state.store
    start = dt.datetime.now(tz=dt.UTC).replace(minute=0, second=0, microsecond=0) - dt.timedelta(
        hours=1
    )
    with store.session() as session:
        session.add(
            PstrykMeterInterval(
                interval_start=start,
                interval_end=start + dt.timedelta(hours=1),
                import_kwh=0.053,
                export_kwh=0.149,
                balance_kwh=-0.096,
                source="pstryk",
            )
        )

    meter = client.get("/api/status").json()["billing_meter"]

    assert meter["source"] == "pstryk"
    assert meter["interval_start"] == start.isoformat()
    assert meter["import_kwh"] == 0.053
    assert meter["export_kwh"] == 0.149
    assert meter["settled"] is True


def test_status_exposes_vehicle_and_control_state(client: TestClient) -> None:
    store = client.app.state.store
    client.app.state.service.ev_charge_to_100_active = True
    now = dt.datetime.now(tz=dt.UTC)
    with store.session() as session:
        session.add(
            EvTelemetry(
                ts=now,
                soc_pct=83.0,
                charging_status="2",
                charging_active=False,
                switch_on=False,
                switch_changed=now,
                power_kw=0.0,
                fault=False,
                stale=False,
            )
        )
        session.add(
            EvControlStatus(
                key="current",
                ts=now,
                desired_on=False,
                planned_on=False,
                action="none",
                reason="optimiser deferred charging",
            )
        )

    body = client.get("/api/status").json()

    assert body["ev"]["soc_pct"] == 83.0
    assert body["ev"]["plugged_in"] is True
    assert body["ev_control"]["override_active"] is True
    assert body["ev_control"]["effective_target_soc_pct"] == 100.0
    assert body["ev_control"]["reason"] == "optimiser deferred charging"


def test_plan_empty(client: TestClient) -> None:
    resp = client.get("/api/plan")
    assert resp.status_code == 200
    assert resp.json() == {"run": None, "steps": []}


def test_plan_includes_ev_charging_energy(client: TestClient) -> None:
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC).replace(second=0, microsecond=0)
    with store.session() as session:
        session.add(
            Run(
                run_id="r1",
                ts=now,
                mode="dry_run",
                horizon_hours=48,
                known_price_hours=24,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="r1",
                interval_start=now,
                dt_hours=0.25,
                ev_charge_kwh=0.45,
                ev_planned_on=True,
            )
        )

    body = client.get("/api/plan").json()

    assert body["steps"][0]["ev_charge_kwh"] == 0.45
    assert body["steps"][0]["ev_planned_on"] is True


def test_plan_includes_average_terminal_power(client: TestClient) -> None:
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC).replace(second=0, microsecond=0)
    with store.session() as session:
        session.add(
            Run(
                run_id="power-run",
                ts=now,
                mode="dry_run",
                horizon_hours=1,
                known_price_hours=1,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="power-run",
                interval_start=now,
                dt_hours=0.5,
                planner_mode="EXPORT",
                commanded_battery_kwh=1.4,
                battery_charge_kwh=2.2,
                battery_discharge_kwh=1.4,
                grid_import_kwh=2.4,
                grid_export_kwh=1.1,
                ev_charge_kwh=1.5,
                ev_planned_on=True,
            )
        )

    step = client.get("/api/plan").json()["steps"][0]

    assert step["mode"] == "EXPORT"
    assert step["commanded_battery_kwh"] == 1.4
    assert "pv_to_battery_kwh" not in step
    assert step["grid_import_kw"] == pytest.approx(4.8)
    assert step["grid_export_kw"] == pytest.approx(2.2)
    assert step["battery_charge_kw"] == pytest.approx(4.4)
    assert step["battery_discharge_kw"] == pytest.approx(2.8)
    assert step["ev_charge_kw"] == pytest.approx(3.0)


def test_plan_power_is_average_rate_not_slot_energy(client: TestClient) -> None:
    """15 minutes at 6 kW is 1.5 kWh; the chart field must be the 6 kW rate."""
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC).replace(second=0, microsecond=0)
    with store.session() as session:
        session.add(
            Run(
                run_id="rate-run",
                ts=now,
                mode="dry_run",
                horizon_hours=1,
                known_price_hours=1,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="rate-run",
                interval_start=now,
                dt_hours=0.25,
                planner_mode="EXPORT",
                commanded_battery_kwh=1.5,
                battery_discharge_kwh=1.5,
                grid_export_kwh=1.5,
            )
        )

    step = client.get("/api/plan").json()["steps"][0]

    assert step["grid_export_kwh"] == pytest.approx(1.5)
    assert step["grid_export_kw"] == pytest.approx(6.0)
    assert step["battery_discharge_kw"] == pytest.approx(6.0)


def test_prices_window(client: TestClient) -> None:
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC)
    floor = now.replace(minute=0, second=0, microsecond=0)
    with store.session() as session:
        for h in range(-4, 5):
            session.add(
                Price(
                    interval_start=floor + dt.timedelta(hours=h),
                    buy_gross=1.0 + h * 0.1,
                    full_price=1.0 + h * 0.1,
                    sell_gross=0.5,
                    source="api",
                )
            )
    resp = client.get("/api/prices?past_hours=3&future_hours=3")
    assert resp.status_code == 200
    body = resp.json()
    # 3h past + current + 3h future = 7 hourly points within the requested window.
    assert len(body["prices"]) == 7
    assert body["current_hour"] is not None
    assert all("buy_gross" in p for p in body["prices"])


def test_activity_returns_a_trailing_day_of_readings_and_issues(client: TestClient) -> None:
    now = dt.datetime.now(tz=dt.UTC)
    early = now - dt.timedelta(hours=23, minutes=59)
    recent = now - dt.timedelta(minutes=1)
    with client.app.state.store.session() as session:
        session.add_all([
            Telemetry(ts=now - dt.timedelta(hours=25), pv_kw=9, stale=False),
            Telemetry(ts=recent, pv_kw=7, stale=True),
            Telemetry(ts=early, pv_kw=2, batt_discharge_kw=1, stale=False),
            Telemetry(ts=now + dt.timedelta(hours=1), pv_kw=8, stale=False),
            OperationalEvent(ts=early, kind="provider_failure",
                             payload='{"provider":"prices","error":"timeout"}'),
            OperationalEvent(ts=recent, kind="provider_recovered", payload="{}"),
            BatteryCommandEvent(event_id="failure", created_at=recent,
                                phase="RESTORE", error_code="local_restore_unverified"),
            BatteryCommandEvent(event_id="success", created_at=recent, phase="ENTRY"),
        ])
    response = client.get("/api/activity")
    assert response.status_code == 200
    body = response.json()
    assert dt.datetime.fromisoformat(body["now"]) - dt.datetime.fromisoformat(
        body["start"]
    ) == dt.timedelta(hours=24)
    assert [(sample["pv_kw"], sample["stale"]) for sample in body["samples"]] == [
        (2, False), (7, True),
    ]
    assert body["samples"][0]["battery_discharge_kw"] == 1
    assert [issue["detail"] for issue in body["issues"]] == [
        "prices: timeout", "local_restore_unverified",
    ]
