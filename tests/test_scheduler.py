from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from apscheduler.events import (
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MISSED,
    EVENT_JOB_SUBMITTED,
    JobSubmissionEvent,
)
from apscheduler.executors.base import run_coroutine_job

from energy_optimizer.config import Settings
from energy_optimizer.scheduler import build_scheduler
from energy_optimizer.service import Service
from energy_optimizer.store import OperationalEvent, Store


def test_scheduler_collects_and_controls_ev_every_minute() -> None:
    settings = Settings(db=":memory:", mqtt_enabled=False)
    store = Store(":memory:")
    store.create_all()
    scheduler = build_scheduler(Service(settings, store))

    job = scheduler.get_job("ev_control")

    assert job is not None
    assert str(job.trigger) == "interval[0:01:00]"


def test_scheduler_registers_serialized_battery_control_and_heartbeat() -> None:
    settings = Settings(
        db=":memory:",
        mqtt_enabled=False,
        battery_control_cadence_seconds=30,
        battery_control_heartbeat_interval_seconds=15,
    )
    store = Store(":memory:")
    store.create_all()
    scheduler = build_scheduler(Service(settings, store))

    control = scheduler.get_job("battery_control")
    heartbeat = scheduler.get_job("battery_heartbeat")
    assert control is not None
    assert heartbeat is not None
    assert control.max_instances == 1
    assert control.coalesce is True
    assert str(control.trigger) == "interval[0:00:30]"
    assert str(heartbeat.trigger) == "interval[0:00:15]"
    assert heartbeat.misfire_grace_time == 2
    assert heartbeat.max_instances == 1
    assert heartbeat.coalesce is True
    assert settings.battery_control_heartbeat_expiry_seconds == 60


@pytest.mark.parametrize("lateness,expected", [(1.3, EVENT_JOB_EXECUTED), (2.1, EVENT_JOB_MISSED)])
async def test_heartbeat_dispatch_grace_uses_real_executor(monkeypatch, lateness, expected):
    now = dt.datetime(2026, 10, 14, 12, tzinfo=dt.UTC)

    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("apscheduler.executors.base.datetime", FixedDateTime)
    store = Store(":memory:")
    store.create_all()
    service = Service(Settings(db=":memory:", mqtt_enabled=False), store)
    calls = []

    async def publish():
        calls.append("fresh_heartbeat")

    monkeypatch.setattr(service, "publish_battery_heartbeat", publish)
    scheduler = build_scheduler(service)
    job = scheduler.get_job("battery_heartbeat")
    events = await run_coroutine_job(
        job, "default", [now - dt.timedelta(seconds=lateness)], "test.heartbeat",
    )
    assert [event.code for event in events] == [expected]
    assert calls == (["fresh_heartbeat"] if expected == EVENT_JOB_EXECUTED else [])
    assert scheduler.get_job("battery_control").misfire_grace_time == 2
    store.engine.dispose()


@pytest.mark.parametrize("job_id", [
    "collect", "prices", "ev_control", "battery_control", "optimise",
])
@pytest.mark.parametrize("lateness,expected", [(1.3, EVENT_JOB_EXECUTED), (2.1, EVENT_JOB_MISSED)])
async def test_ordinary_dispatch_grace_drops_stale_work(monkeypatch, job_id, lateness, expected):
    now = dt.datetime.now(dt.UTC)

    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("apscheduler.executors.base.datetime", FixedDateTime)
    store = Store(":memory:")
    store.create_all()
    service = Service(Settings(db=":memory:", mqtt_enabled=False), store)
    calls = []

    async def called(*args, **kwargs):
        calls.append(True)

    for method in (
        "collect_telemetry", "refresh_prices", "refresh_meter_values",
        "collect_ev_telemetry", "control_ev_charging", "run_optimise", "control_battery",
    ):
        monkeypatch.setattr(service, method, called)
    monkeypatch.setattr(service, "ev_planning_signature", lambda: None)
    scheduler = build_scheduler(service)
    job = scheduler.get_job(job_id)
    assert job.coalesce is True and job.max_instances == 1
    events = await run_coroutine_job(
        job, "default", [now - dt.timedelta(seconds=lateness)], "test.ordinary",
    )
    assert [event.code for event in events] == [expected]
    assert bool(calls) == (expected == EVENT_JOB_EXECUTED)


def test_dispatch_delay_evidence_is_only_recorded_for_late_submissions():
    from sqlalchemy import select

    store = Store(":memory:")
    store.create_all()
    scheduler = build_scheduler(Service(Settings(db=":memory:", mqtt_enabled=False), store))
    for delay in (0, 1.3):
        scheduler._dispatch_event(JobSubmissionEvent(
            EVENT_JOB_SUBMITTED, "collect", "default",
            [dt.datetime.now(dt.UTC) - dt.timedelta(seconds=delay)],
        ))
    with store.session() as session:
        events = list(session.scalars(select(OperationalEvent)))
    assert len(events) == 1 and events[0].kind == "scheduler_dispatch_delay"


def test_scheduler_registers_daily_operational_history_cleanup() -> None:
    settings = Settings(db=":memory:", mqtt_enabled=False)
    store = Store(":memory:")
    store.create_all()
    scheduler = build_scheduler(Service(settings, store))

    job = scheduler.get_job("cleanup_history")
    assert job is not None
    assert "hour='0'" in str(job.trigger)
    assert "minute='15'" in str(job.trigger)


async def test_periodic_and_post_plan_control_coalesce_one_latest_refresh(monkeypatch):
    store = Store(":memory:")
    store.create_all()
    service = Service(Settings(db=":memory:", mqtt_enabled=False), store)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow_control():
        calls.append("control")
        if len(calls) == 1:
            entered.set()
            await release.wait()

    async def plan(*, prepare):
        pass

    async def ev_control():
        pass

    monkeypatch.setattr(service, "control_battery", slow_control)
    monkeypatch.setattr(service, "run_optimise", plan)
    monkeypatch.setattr(service, "control_ev_charging", ev_control)
    scheduler = build_scheduler(service)
    owner = asyncio.create_task(scheduler.get_job("battery_control").func())
    await entered.wait()
    for _ in range(5):
        await asyncio.wait_for(scheduler.get_job("optimise").func(), 1)
    assert calls == ["control"]
    release.set()
    await asyncio.wait_for(owner, 1)
    assert calls == ["control", "control"]
    await scheduler.get_job("battery_control").func()
    assert calls == ["control", "control", "control"]


async def test_cancelled_routine_owner_releases_coalescing_state(monkeypatch):
    store = Store(":memory:")
    store.create_all()
    service = Service(Settings(db=":memory:", mqtt_enabled=False), store)
    entered = asyncio.Event()
    calls = []

    async def control():
        calls.append("control")
        if len(calls) == 1:
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(service, "control_battery", control)
    scheduler = build_scheduler(service)
    job = scheduler.get_job("battery_control")
    owner = asyncio.create_task(job.func())
    await entered.wait()
    await job.func()
    owner.cancel()
    import pytest

    with pytest.raises(asyncio.CancelledError):
        await owner
    await asyncio.wait_for(job.func(), 1)
    assert calls == ["control", "control"]


async def test_startup_and_optimise_refresh_ev_before_planning_and_control() -> None:
    calls: list[str] = []

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        def ev_planning_signature(self):
            return ("observed_load", False)

        async def bootstrap(self):
            calls.append("bootstrap")

        async def collect_telemetry(self):
            calls.append("telemetry")

        async def collect_ev_telemetry(self):
            calls.append("ev")

        async def run_optimise(self, *, prepare):
            await prepare()
            calls.append("optimise")

        async def control_ev_charging(self):
            calls.append("control")

        async def control_battery(self, now=None, force_fallback: bool = False):
            calls.append("battery")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

        async def publish_battery_heartbeat(self):
            calls.append("heartbeat")

        async def refresh_prices(self):
            calls.append("prices")

        async def refresh_meter_values(self):
            calls.append("meter")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]

    await scheduler.get_job("bootstrap").func()
    assert calls == ["bootstrap", "telemetry", "ev", "optimise", "control", "battery"]

    calls.clear()
    await scheduler.get_job("optimise").func()
    assert calls == ["ev", "optimise", "control", "battery"]

    calls.clear()
    await scheduler.get_job("prices").func()
    assert calls == ["prices", "meter"]


async def test_meter_refresh_runs_even_when_price_refresh_fails() -> None:
    calls: list[str] = []

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        async def refresh_prices(self):
            calls.append("prices")
            raise RuntimeError("pricing unavailable")

        async def refresh_meter_values(self):
            calls.append("meter")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]

    await scheduler.get_job("prices").func()

    assert calls == ["prices", "meter"]


async def test_ev_control_runs_during_in_progress_optimisation_pipeline() -> None:
    calls: list[str] = []
    optimise_started = asyncio.Event()
    release_optimise = asyncio.Event()

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        def ev_planning_signature(self):
            return ("observed_load", False)

        async def collect_ev_telemetry(self):
            calls.append("ev")

        async def run_optimise(self, *, prepare):
            await prepare()
            calls.append("optimise")
            optimise_started.set()
            await release_optimise.wait()

        async def control_ev_charging(self):
            calls.append("control")

        async def control_battery(self, now=None, force_fallback: bool = False):
            calls.append("battery")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]
    optimise_task = asyncio.create_task(scheduler.get_job("optimise").func())
    await optimise_started.wait()
    control_task = asyncio.create_task(scheduler.get_job("ev_control").func())
    await asyncio.wait_for(control_task, 1)

    assert calls == ["ev", "optimise", "ev", "control"]

    release_optimise.set()
    await asyncio.gather(optimise_task, control_task)
    assert calls == ["ev", "optimise", "ev", "control", "control", "battery"]


async def test_battery_control_runs_during_in_progress_optimisation_pipeline() -> None:
    calls: list[str] = []
    optimise_started = asyncio.Event()
    release_optimise = asyncio.Event()

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        def ev_planning_signature(self):
            return ("observed_load", False)

        async def collect_ev_telemetry(self):
            calls.append("ev")

        async def run_optimise(self, *, prepare):
            await prepare()
            calls.append("optimise")
            optimise_started.set()
            await release_optimise.wait()

        async def control_ev_charging(self):
            calls.append("ev_control")

        async def control_battery(self, now=None, force_fallback: bool = False):
            calls.append("battery")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]
    optimise_task = asyncio.create_task(scheduler.get_job("optimise").func())
    await optimise_started.wait()
    battery_task = asyncio.create_task(scheduler.get_job("battery_control").func())
    await asyncio.wait_for(battery_task, 1)

    assert calls == ["ev", "optimise", "battery"]

    release_optimise.set()
    await asyncio.gather(optimise_task, battery_task)
    assert calls == ["ev", "optimise", "battery", "ev_control", "battery"]


async def test_ev_control_still_attempts_fail_safe_control_when_collection_fails() -> None:
    calls: list[str] = []

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        async def collect_ev_telemetry(self):
            calls.append("ev")
            raise RuntimeError("collection failed")

        async def control_ev_charging(self, force_off: bool = False):
            calls.append(f"control:{force_off}")

        async def control_battery(self, now=None, force_fallback: bool = False):
            calls.append("battery")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

        async def run_optimise(self, *, prepare):
            await prepare()
            calls.append("optimise")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]

    await scheduler.get_job("ev_control").func()
    assert calls == ["ev", "control:True"]

    calls.clear()
    await scheduler.get_job("optimise").func()
    assert calls == ["ev", "control:True"]


async def test_optimise_failure_does_not_write_battery_while_local() -> None:
    calls: list[str] = []

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        def ev_planning_signature(self):
            return ("observed_load", False)

        async def collect_ev_telemetry(self):
            calls.append("ev")

        async def run_optimise(self, *, prepare):
            await prepare()
            calls.append("optimise")
            raise RuntimeError("solver boom")

        async def control_ev_charging(self, force_off: bool = False):
            calls.append(f"control:{force_off}")

        async def control_battery(self, now=None, force_fallback: bool = False):
            calls.append("battery")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]
    await scheduler.get_job("optimise").func()
    assert calls == ["ev", "optimise", "control:True"]


async def test_collect_failure_does_not_write_battery_while_local() -> None:
    calls: list[str] = []

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        async def collect_telemetry(self):
            calls.append("telemetry")
            raise RuntimeError("ha down")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]
    await scheduler.get_job("collect").func()
    assert calls == ["telemetry"]


async def test_battery_job_exception_attempts_local_restore() -> None:
    calls: list[str] = []

    class FakeService:
        settings = Settings(db=":memory:", mqtt_enabled=False)

        async def control_battery(self):
            calls.append("battery")
            raise RuntimeError("lifecycle failure")

        async def fallback_battery(self, reason: str, command_id=None):
            calls.append(f"battery_fallback:{reason}")

    scheduler = build_scheduler(FakeService())  # type: ignore[arg-type]

    await scheduler.get_job("battery_control").func()

    assert calls == ["battery", "battery_fallback:control_job_exception"]
