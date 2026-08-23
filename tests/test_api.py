from __future__ import annotations

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient

from energy_optimizer.config import Settings
from energy_optimizer.store import (
    ControlAction,
    ControllerStateRow,
    EvControlStatus,
    EvPlanStep,
    EvTelemetry,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    Telemetry,
)
from energy_optimizer.web import create_app


@pytest.fixture
def client(settings: Settings) -> TestClient:
    app = create_app(settings, run_scheduler=False)
    with TestClient(app) as c:
        yield c


def test_healthz(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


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
    assert body["ev_control"]["opportunistic_grid_allowed"] is False
    assert body["ev_control"]["forecast_surplus_factor"] == 0.8
    assert body["ev_control"]["battery_reserve_pct"] == 15.0
    assert body["ev_control"]["battery_hard_floor_pct"] == 0.0
    assert (
        "Guaranteed Mercedes departure charging may consume"
        in body["ev_control"]["policy_explanation"]
    )
    assert body["billing_meter"] is None
    bc = body["battery_control"]
    assert bc["mode"] == "dry_run"
    assert bc["battery_control_enabled"] is False
    assert bc["gates_ok"] is False
    assert bc["effective_state"] == "DRY_RUN"
    assert bc["watchdog_healthy"] is False
    assert bc["watchdog_reason"] == "watchdog_mapping_missing"
    assert "arm_token_configured" not in bc
    assert "number_register_ack_reliable" not in bc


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
            )
        )

    run = client.get("/api/status").json()["last_run"]

    assert run["safety"] == safety


def test_status_reports_expired_lockout_as_cleared(client: TestClient) -> None:
    """Backoff lockouts expire automatically; they are not sticky after lockout_until."""
    store = client.app.state.store
    now = dt.datetime.now(tz=dt.UTC)
    with store.session() as session:
        state = session.get(ControllerStateRow, "current")
        assert state is not None
        state.state = "LOCKOUT"
        state.lockout_reason = "fallback_unverified"
        state.lockout_until = now - dt.timedelta(seconds=1)

    body = client.get("/api/status").json()["battery_control"]

    assert body["lockout"]["active"] is False
    assert body["effective_state"] != "LOCKOUT"

def test_control_actions_history_is_read_only(client: TestClient) -> None:
    store = client.app.state.store
    with store.session() as session:
        from energy_optimizer.control_store import finalize_action, persist_pending_action

        persist_pending_action(
            session,
            command_id="hist-1",
            source_run_id="shadow-run",
            interval_start=None,
            intent={"direction": "CHARGE", "shadow": True, "evidence": {"would_authorize": False}},
            authorization_allowed=False,
            blockers=["mode_not_control", "battery_control_disabled"],
            requested_state="CHARGE",
        )
        finalize_action(
            session,
            "hist-1",
            observed_state="DISARMED",
            physical={"shadow": True, "ha_writes": 0},
            result="shadow",
            error_code="mode_not_control,battery_control_disabled",
        )

    resp = client.get("/api/control/actions")
    assert resp.status_code == 200
    actions = resp.json()["actions"]
    assert actions[0]["command_id"] == "hist-1"
    assert actions[0]["result"] == "shadow"
    assert actions[0]["requested_state"] == "CHARGE"
    assert actions[0]["observed_state"] == "DISARMED"
    assert actions[0]["physical_verification"] == {"shadow": True, "ha_writes": 0}
    # Actuation is deployment configuration; stopping the container is the override.
    assert client.post("/api/control/actuation", json={"enabled": False}).status_code == 405
    assert client.post("/api/control/lockout/clear").status_code == 200


def test_manual_charge_endpoint_arms_bounded_request(client: TestClient) -> None:
    settings = client.app.state.settings

    # Refused while the grid-charge gate is closed.
    refused = client.post("/api/control/manual-charge", json={"target_kw": 2.0})
    assert refused.status_code == 400
    assert "grid_charge_enabled" in refused.json()["detail"]

    settings.battery_control_grid_charge_enabled = True
    armed = client.post(
        "/api/control/manual-charge", json={"target_kw": 2.0, "duration_seconds": 600}
    )
    assert armed.status_code == 200
    manual = armed.json()["manual_charge"]
    assert manual["target_kw"] == 2.0
    assert manual["seconds_remaining"] <= 600

    status = client.get("/api/status").json()["battery_control"]["manual_charge"]
    assert status["request_id"] == manual["request_id"]

    assert client.request("DELETE", "/api/control/manual-charge").status_code == 200
    assert client.get("/api/status").json()["battery_control"]["manual_charge"] is None


def test_manual_charge_rejects_target_above_configured_cap(client: TestClient) -> None:
    settings = client.app.state.settings
    settings.battery_control_grid_charge_enabled = True

    resp = client.post("/api/control/manual-charge", json={"target_kw": 9.0})

    assert resp.status_code == 400
    assert "max_charge_kw" in resp.json()["detail"]
    assert client.get("/api/status").json()["battery_control"]["manual_charge"] is None


def test_manual_command_endpoint_arms_export_direction(client: TestClient) -> None:
    settings = client.app.state.settings

    # Refused while the export gate is closed, even with discharge authorized.
    settings.battery_control_authorize_discharge = True
    settings.battery_control_supported_directions = ["FALLBACK", "IDLE", "CHARGE", "DISCHARGE"]
    refused = client.post(
        "/api/control/manual-command", json={"direction": "EXPORT", "target_kw": 0.5}
    )
    assert refused.status_code == 400
    assert "battery_export_enabled" in refused.json()["detail"]

    settings.battery_export_enabled = True
    armed = client.post(
        "/api/control/manual-command",
        json={"direction": "EXPORT", "target_kw": 0.5, "duration_seconds": 600},
    )
    assert armed.status_code == 200
    manual = armed.json()["manual_command"]
    assert manual["direction"] == "EXPORT"
    assert manual["target_kw"] == 0.5

    battery = client.get("/api/status").json()["battery_control"]
    assert battery["manual_command"]["request_id"] == manual["request_id"]
    # The charge-only compatibility view stays empty for a non-charge command.
    assert battery["manual_charge"] is None

    assert client.request("DELETE", "/api/control/manual-command").status_code == 200
    assert client.get("/api/status").json()["battery_control"]["manual_command"] is None


def test_supervised_reentry_requires_attended_true(client: TestClient) -> None:
    response = client.post(
        "/api/control/reentry",
        json={
            "direction": "CHARGE",
            "target_kw": 0.5,
            "duration_seconds": 60,
            "attended": False,
        },
    )

    assert response.status_code == 422


def test_supervised_reentry_returns_atomic_service_result(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = {
        "armed": True,
        "request_id": "reentry-1",
        "completion_policy": ["verified_fallback", "hold_lockout"],
        "phase": "B_COMMAND",
        "baseline": {"ready": True, "reason_codes": []},
    }

    async def request_reentry(**kwargs: object) -> dict[str, object]:
        assert kwargs["direction"] == "DISCHARGE"
        assert kwargs["target_kw"] == 0.5
        return expected

    monkeypatch.setattr(
        client.app.state.service, "request_supervised_reentry", request_reentry
    )
    response = client.post(
        "/api/control/reentry",
        json={
            "direction": "DISCHARGE",
            "target_kw": 0.5,
            "duration_seconds": 60,
            "attended": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == expected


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
        session.add(PlanStep(run_id="r1", interval_start=now, dt_hours=0.25))
        session.add(
            EvPlanStep(
                run_id="r1",
                interval_start=now,
                charge_kwh=0.45,
                planned_on=True,
            )
        )

    body = client.get("/api/plan").json()

    assert body["steps"][0]["ev_charge_kwh"] == 0.45
    assert body["steps"][0]["ev_planned_on"] is True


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


def test_shadow_observations_compare_finished_shadow_interval(client: TestClient) -> None:
    store = client.app.state.store
    start = dt.datetime.now(tz=dt.UTC).replace(second=0, microsecond=0) - dt.timedelta(minutes=30)
    with store.session() as session:
        session.add(
            ControlAction(
                command_id="shadow-observation-1",
                source_run_id="run-1",
                interval_start=start,
                intent_json='{"direction":"CHARGE","requested_power_kw":0.5,"shadow":true}',
                authorization_allowed=False,
                blockers_json='["mode_not_control"]',
                requested_state="CHARGE",
                observed_state="DISARMED",
                physical_json='{"shadow":true,"ha_writes":0}',
                result="shadow",
            )
        )
        for minute, charge in ((1, 0.45), (6, 0.52)):
            session.add(
                Telemetry(
                    ts=start + dt.timedelta(minutes=minute),
                    batt_charge_kw=charge,
                    batt_discharge_kw=0.0,
                    stale=False,
                )
            )

    resp = client.get("/api/control/shadow-observations")

    assert resp.status_code == 200
    observation = resp.json()["observations"][0]
    assert observation["command_id"] == "shadow-observation-1"
    assert observation["status"] == "match"
    assert observation["actual_direction"] == "CHARGE"
    assert observation["sample_count"] == 2
