from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import httpx
import pytest
from apscheduler.events import EVENT_JOB_MAX_INSTANCES, JobSubmissionEvent
from fastapi.testclient import TestClient
from sqlalchemy import select

from energy_optimizer.action_store import record_diagnostic
from energy_optimizer.config import PvPlane
from energy_optimizer.diagnostics import (
    provider_health,
    provider_result,
    read_state,
    solver_result,
    write_state,
)
from energy_optimizer.forecast.pv import PvForecaster, _parse_local_naive_to_utc
from energy_optimizer.scheduler import build_scheduler
from energy_optimizer.service import Service
from energy_optimizer.store import OperationalEvent, OperationalState, Price, SchemaMetadata, Store
from energy_optimizer.web import create_app


@pytest.mark.parametrize(("timestamp", "hour"), [
    ("2026-09-25 12:00:00", 10), ("2026-12-25 12:00:00", 11),
    ("2026-10-25T02:00:00+02:00", 0), ("2026-10-25T02:00:00+01:00", 1),
])
def test_provider_timezone_conversion(timestamp, hour):
    assert _parse_local_naive_to_utc(timestamp, "Europe/Warsaw").hour == hour


@pytest.mark.parametrize("timestamp", ["2026-10-25 02:00:00", "2026-03-29 02:00:00"])
def test_ambiguous_or_nonexistent_forecast_hour_is_not_guessed(timestamp):
    assert _parse_local_naive_to_utc(timestamp, "Europe/Warsaw") is None


async def test_forecast_cache_survives_restart_rate_limit_and_expires(tmp_path, monkeypatch):
    path = str(tmp_path / "cache.sqlite")
    store = Store(path)
    store.create_all()
    now = dt.datetime(2026, 9, 25, 10, tzinfo=dt.UTC)
    clock = [now]
    monkeypatch.setattr("energy_optimizer.forecast.pv.utcnow", lambda: clock[0])
    calls = []

    def response(request):
        calls.append(request)
        assert dict(request.url.params) == {"full": "1", "time": "utc"}
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "28800"})
        return httpx.Response(200, json={
            "result": {"2026-09-25 12:00:00": 1000},
            "message": {"info": {"timezone": "Europe/Warsaw"}},
        })

    async def forecast():
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            async with PvForecaster(50, 20, [PvPlane(peak_kwp=7, tilt=35, azimuth=0)],
                                    client=client, store=store) as pv:
                return await pv.forecast()

    first = await forecast()
    assert first[0].interval_start == now
    store.engine.dispose()
    store = Store(path)
    store.create_all()
    assert await forecast() == first
    assert len(calls) == 1
    clock[0] += dt.timedelta(minutes=31)
    assert await forecast() == first
    assert len(calls) == 2
    health = next(iter(provider_health(store, clock[0]).values()))
    assert health["consecutive_failures"] == 1
    assert health["data_state"] == "cached"
    clock[0] += dt.timedelta(minutes=31)
    older = await forecast()
    assert older[0].energy_kwh == first[0].energy_kwh
    assert older[0].confidence == "cached"
    health = next(iter(provider_health(store, clock[0]).values()))
    assert health["confidence"] == "cached"
    assert health["retry_reason"] == "rate_limit"
    assert health["next_fetch"] == (now + dt.timedelta(minutes=31, hours=8)).isoformat()
    clock[0] = now + dt.timedelta(hours=6, seconds=1)
    assert await forecast() == []
    assert len(calls) == 2  # Retry-After remains in force after cache expiry
    assert next(iter(provider_health(store, clock[0]).values()))["data_state"] == "stale"
    clock[0] += dt.timedelta(hours=3)
    await forecast()
    health = next(iter(provider_health(store, clock[0]).values()))
    assert health["consecutive_failures"] == 0
    assert health["recovered_at"] == clock[0].isoformat()


async def test_forecast_deadlines_align_to_planning_opportunities(store, monkeypatch):
    start = dt.datetime(2026, 9, 25, 10, tzinfo=dt.UTC)
    clock = [start + dt.timedelta(microseconds=800000)]
    monkeypatch.setattr("energy_optimizer.forecast.pv.utcnow", lambda: clock[0])
    calls = []

    def response(request):
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(503)
        if len(calls) == 3:
            raise httpx.ConnectError("temporary", request=request)
        return httpx.Response(200, json={"result": {start.isoformat(): 1000}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        async with PvForecaster(50, 20, [PvPlane(peak_kwp=7, tilt=35, azimuth=0)],
                                client=client, store=store) as pv:
            await pv.forecast()
            for minutes, expected_calls in [(15, 1), (30, 2), (45, 3), (60, 4)]:
                clock[0] = start + dt.timedelta(minutes=minutes, microseconds=100)
                assert await pv.forecast()
                assert len(calls) == expected_calls
                health = next(iter(provider_health(store, clock[0]).values()))
                expected_minutes = minutes + (15 if minutes in (30, 45) else 30)
                if minutes != 15:
                    assert health["next_fetch"] == (
                        start + dt.timedelta(minutes=expected_minutes)
                    ).isoformat()
    assert health["consecutive_failures"] == 0


async def test_partial_plane_failure_is_low_confidence(store):
    def response(request):
        if request.url.path.endswith("/8.0"):
            return httpx.Response(503)
        return httpx.Response(200, json={"result": {"2026-09-25T12:00:00Z": 1000}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        async with PvForecaster(50, 20, [PvPlane(peak_kwp=p, tilt=35, azimuth=0)
                                        for p in (7, 8)], client=client, store=store) as pv:
            points = await pv.forecast()
    assert points and all(point.confidence == "low_confidence" for point in points)


@pytest.mark.parametrize("retry_after,retry_at", [
    ("1800", "2026-09-25T10:30:02.800000+00:00"),
    ("Fri, 25 Sep 2026 10:45:00 GMT", "2026-09-25T10:45:00+00:00"),
    ("invalid", "2026-09-25T10:30:00+00:00"),
])
async def test_rate_limit_deadline_is_not_bypassed(store, monkeypatch, retry_after, retry_at):
    clock = [dt.datetime(2026, 9, 25, 10, microsecond=800000, tzinfo=dt.UTC)]
    monkeypatch.setattr("energy_optimizer.forecast.pv.utcnow", lambda: clock[0])
    calls = []

    def response(request):
        calls.append(request)
        clock[0] += dt.timedelta(seconds=2)
        return httpx.Response(429, headers={"Retry-After": retry_after})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        async with PvForecaster(50, 20, [PvPlane(peak_kwp=7, tilt=35, azimuth=0)],
                                client=client, store=store) as pv:
            assert await pv.forecast() == []
            assert next(iter(provider_health(store, clock[0]).values()))["next_fetch"] == retry_at
            clock[0] = dt.datetime.fromisoformat(retry_at) - dt.timedelta(microseconds=1)
            assert await pv.forecast() == []
            assert len(calls) == 1
            clock[0] += dt.timedelta(microseconds=1)
            assert await pv.forecast() == []
            assert len(calls) == 2


@pytest.mark.parametrize("payload", [[], {"result": []}, {"result": {}, "message": "invalid"}])
async def test_malformed_provider_response_has_health_evidence(store, payload):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=payload)
    )) as client:
        async with PvForecaster(50, 20, [PvPlane(peak_kwp=7, tilt=35, azimuth=0)],
                                client=client, store=store) as pv:
            assert await pv.forecast() == []
    health = next(iter(provider_health(store).values()))
    assert health["consecutive_failures"] == 1
    assert health["data_state"] == "unknown"


def test_provider_failures_preserve_coverage_and_record_single_recovery(store):
    now = dt.datetime(2026, 9, 25, 10, tzinfo=dt.UTC)
    provider_result(store, "pstryk_prices", coverage=[now.isoformat()], now=now)
    for _ in range(3):
        provider_result(store, "pstryk_prices", error="http_503", now=now)
    health = provider_health(store, now)["pstryk_prices"]
    assert health["current_data_usable"]
    assert health["consecutive_failures"] == 3
    provider_result(store, "pstryk_prices", coverage=[now.isoformat()], now=now)
    provider_result(store, "pstryk_prices", coverage=[now.isoformat()], now=now)
    with store.session() as session:
        events = list(session.scalars(select(OperationalEvent)))
    assert [event.kind for event in events] == ["provider_failure", "provider_recovered"]
    assert json.loads(events[-1].payload)["failed_refreshes"] == 3


async def test_scheduler_skip_has_phase_timestamp_and_recovery(settings, store, monkeypatch):
    service = Service(settings, store)
    entered, release = asyncio.Event(), asyncio.Event()
    clock = [0.0]
    monkeypatch.setattr("energy_optimizer.scheduler.time",
                        SimpleNamespace(perf_counter=lambda: clock[0]))

    async def control():
        service._battery_activity = {"phase": "neutral_start", "action_id": "action-1"}
        entered.set()
        await release.wait()

    heartbeat = []

    async def publish():
        heartbeat.append(True)

    monkeypatch.setattr(service, "control_battery", control)
    monkeypatch.setattr(service, "publish_battery_heartbeat", publish)
    scheduler = build_scheduler(service)
    task = asyncio.create_task(scheduler.get_job("battery_control").func())
    await entered.wait()
    clock[0] = 31
    scheduled = dt.datetime.now(dt.UTC)
    scheduler._dispatch_event(JobSubmissionEvent(
        EVENT_JOB_MAX_INSTANCES, "battery_control", "default", [scheduled]
    ))
    await scheduler.get_job("battery_heartbeat").func()
    assert heartbeat == [True]
    release.set()
    await task
    with store.session() as session:
        events = list(session.scalars(select(OperationalEvent).order_by(OperationalEvent.id)))
    skip = json.loads(events[0].payload)
    assert skip["scheduled_run_times"] == [scheduled.isoformat()]
    assert skip["control"] == {"phase": "neutral_start", "action_id": "action-1"}
    assert skip["cadence_exceeded"]
    assert events[-1].kind == "scheduler_recovery"


def test_solver_episode_survives_restart_until_actionable_recovery(tmp_path):
    path = str(tmp_path / "episodes.sqlite")
    store = Store(path)
    store.create_all()
    for run_id in ("a", "b"):
        solver_result(store, run_id, status="feasible_timeout", actionable=False,
                      diagnostics={"stages": []}, replay={"intervals": []})
    store.engine.dispose()
    store = Store(path)
    store.create_all()
    solver_result(store, "c", status="optimal", actionable=False, diagnostics={}, replay={})
    assert read_state(store, "solver_episode")["active"]
    solver_result(store, "d", status="optimal", actionable=True,
                  diagnostics={"optimality_scope": "joint"}, replay={})
    episode = read_state(store, "solver_episode")
    assert episode["count"] == 2
    assert not episode["active"]
    assert episode["recovery_run_id"] == "d"
    assert read_state(store, "solver_replay")["run_id"] == "b"


def test_event_api_pagination_preserves_evidence_and_hides_replay(settings):
    app = create_app(settings, run_scheduler=False)
    with TestClient(app) as client:
        store = app.state.store
        with store.session() as session:
            for i in range(5):
                record_diagnostic(session, "action", {"phase": "test", "sequence": i})
        write_state(store, "solver_replay", {"private_inputs": [12345]})
        rows = []
        cursor = None
        while True:
            params = {"limit": 2, "action_id": "action"}
            if cursor:
                params["before"] = cursor
            response = client.get("/api/control/events", params=params)
            assert response.status_code == 200
            page = response.json()
            rows.extend(page["events"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len({row["event_id"] for row in rows}) == 5
        assert sorted(row["evidence"]["sequence"] for row in rows) == list(range(5))
        keys = [(row["created_at"], row["event_id"]) for row in rows]
        assert keys == sorted(keys, reverse=True)
        assert "private_inputs" not in client.get("/api/diagnostics").text
        assert client.get("/api/control/events?before=unknown").status_code == 400


def test_v5_migration_keeps_diagnostic_and_existing_schema(tmp_path):
    path = str(tmp_path / "migration.sqlite")
    store = Store(path)
    store.create_all()
    with store.session() as session:
        session.get(SchemaMetadata, "schema").version = 5
        session.add(Price(interval_start=dt.datetime(2026, 9, 25, tzinfo=dt.UTC), buy_gross=1.2))
    OperationalState.__table__.drop(store.engine)
    OperationalEvent.__table__.drop(store.engine)
    store.engine.dispose()
    store = Store(path)
    store.create_all()
    write_state(store, "test", {"new_table": True})
    assert read_state(store, "test") == {"new_table": True}
    with store.session() as session:
        assert session.get(SchemaMetadata, "schema").version == 6
        assert session.scalar(select(Price)).buy_gross == 1.2


def test_replay_loader_opens_snapshot_without_mutating_database(tmp_path):
    import runpy
    from pathlib import Path

    store = Store(str(tmp_path / "offline.sqlite"))
    store.create_all()
    snapshot = {"run_id": "test", "intervals": [], "params": {}, "soc_start_kwh": 2}
    write_state(store, "solver_replay", snapshot)
    store.engine.dispose()
    load = runpy.run_path("tools/replay_solver_episode.py")["load_snapshot"]
    assert load(Path(store.db_path)) == snapshot
    assert read_state(store, "solver_replay") == snapshot
