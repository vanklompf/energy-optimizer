from __future__ import annotations

import logging
from types import SimpleNamespace

from fastapi.testclient import TestClient

import energy_optimizer.__main__ as app_main
import energy_optimizer.scheduler as scheduler
import energy_optimizer.service as service_module
from energy_optimizer.web import create_app


def test_configure_logging_quiets_noisy_dependency_loggers() -> None:
    assert hasattr(app_main, "configure_logging")

    app_main.configure_logging("INFO")

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("apscheduler.executors.default").level == logging.WARNING
    assert logging.getLogger("uvicorn.access").level == logging.WARNING


def test_main_disables_uvicorn_success_access_log(monkeypatch) -> None:
    settings = SimpleNamespace(log_level="INFO", http_host="127.0.0.1", http_port=8320)
    captured: dict[str, object] = {}

    monkeypatch.setattr(app_main, "get_settings", lambda: settings)
    monkeypatch.setattr(app_main, "create_app", lambda value: object())
    monkeypatch.setattr(app_main.uvicorn, "run", lambda app, **kwargs: captured.update(kwargs))

    app_main.main()

    assert captured["access_log"] is False


def test_fast_scheduler_job_duration_is_debug_only(caplog) -> None:
    assert hasattr(scheduler, "log_job_duration")
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.scheduler")

    scheduler.log_job_duration("battery_heartbeat", scheduler.SLOW_JOB_DURATION_MS - 1)

    record = caplog.records[-1]
    assert record.levelno == logging.DEBUG
    assert "job_id=battery_heartbeat" in record.getMessage()


def test_slow_scheduler_job_duration_remains_visible_at_info(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.scheduler")

    scheduler.log_job_duration("optimise", scheduler.SLOW_JOB_DURATION_MS)

    record = caplog.records[-1]
    assert record.levelno == logging.INFO
    assert "job_id=optimise" in record.getMessage()


def test_fresh_site_telemetry_is_debug_only(caplog) -> None:
    assert hasattr(service_module, "log_site_telemetry")
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_site_telemetry(stale=False)

    assert caplog.records[-1].levelno == logging.DEBUG


def test_stale_site_telemetry_remains_visible_as_warning(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_site_telemetry(stale=True)

    assert caplog.records[-1].levelno == logging.WARNING


def test_healthy_ev_telemetry_is_debug_only(caplog) -> None:
    assert hasattr(service_module, "log_ev_telemetry")
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_ev_telemetry(
        soc_pct=50.0,
        status="connected",
        switch_on=False,
        fault=False,
        stale=False,
    )

    assert caplog.records[-1].levelno == logging.DEBUG


def test_faulted_ev_telemetry_remains_visible_as_warning(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_ev_telemetry(
        soc_pct=50.0,
        status="connected",
        switch_on=False,
        fault=True,
        stale=False,
    )

    assert caplog.records[-1].levelno == logging.WARNING


def test_stale_ev_telemetry_remains_visible_as_warning(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_ev_telemetry(
        soc_pct=None,
        status=None,
        switch_on=None,
        fault=False,
        stale=True,
    )

    assert caplog.records[-1].levelno == logging.WARNING


def test_noop_ev_control_decision_is_debug_only(caplog) -> None:
    assert hasattr(service_module, "log_ev_control_decision")
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_ev_control_decision(
        "none", "planned charging slot active", changed=False
    )

    assert caplog.records[-1].levelno == logging.DEBUG


def test_safety_noop_state_change_remains_visible_at_info(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_ev_control_decision(
        "none", "grid connection is not confirmed On Grid", changed=True
    )

    assert caplog.records[-1].levelno == logging.INFO


def test_ev_relay_action_remains_visible_at_info(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="energy_optimizer.service")

    service_module.log_ev_control_decision("turn_off", "target reached")

    assert caplog.records[-1].levelno == logging.INFO


def test_unsuccessful_http_response_remains_visible(settings, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="energy_optimizer.web.app")
    client = TestClient(create_app(settings, run_scheduler=False))

    response = client.get("/auth/login")

    assert response.status_code == 404
    assert any(
        record.levelno == logging.WARNING
        and "method=GET" in record.getMessage()
        and "path=/auth/login" in record.getMessage()
        and "status=404" in record.getMessage()
        for record in caplog.records
    )


def test_successful_http_response_stays_out_of_info_log(settings, caplog) -> None:
    caplog.set_level(logging.INFO, logger="energy_optimizer.web.app")
    client = TestClient(create_app(settings, run_scheduler=False))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert not any("HTTP response:" in record.getMessage() for record in caplog.records)


def test_unhandled_http_exception_remains_visible(settings, caplog) -> None:
    caplog.set_level(logging.ERROR, logger="energy_optimizer.web.app")
    app = create_app(settings, run_scheduler=False)

    @app.get("/test-unhandled-error")
    async def unhandled_error() -> None:
        raise RuntimeError("deliberate test failure")

    app.router.routes.insert(0, app.router.routes.pop())
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get("/test-unhandled-error")

    assert response.status_code == 500
    assert any(
        record.levelno == logging.ERROR
        and "method=GET" in record.getMessage()
        and "path=/test-unhandled-error" in record.getMessage()
        and "status=500" in record.getMessage()
        for record in caplog.records
    )
