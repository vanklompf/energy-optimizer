"""APScheduler wiring.

Jobs (single Uvicorn process to avoid duplicate jobs):
- collect telemetry: every 1 minute
- refresh Pstryk prices and settled meter values: every 15 minutes
- optimise: every 15 minutes (aligned)
- EV control: every 1 minute
- battery control: short cadence (serialized, coalesce)
- battery heartbeat: independent of optimization
- operational-history cleanup: 00:15 local

Each job wraps the async service method and swallows/logs exceptions so one failure never
kills the scheduler.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_MAX_INSTANCES,
    EVENT_JOB_MISSED,
    EVENT_JOB_SUBMITTED,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .diagnostics import record_event
from .service import Service

logger = logging.getLogger(__name__)

SLOW_JOB_DURATION_MS = 5_000.0


def log_job_duration(job_id: str, duration_ms: float) -> None:
    """Keep normal scheduler timing at DEBUG while surfacing unusually slow jobs."""
    log = logger.info if duration_ms >= SLOW_JOB_DURATION_MS else logger.debug
    log("APScheduler job duration: job_id=%s duration_ms=%.1f", job_id, duration_ms)


def build_scheduler(service: Service) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=service.settings.tz)
    ev_pipeline_lock = asyncio.Lock()
    plan_pipeline_lock = asyncio.Lock()
    last_ev_signature: tuple[object, ...] | None = None
    cadence = max(1, int(service.settings.battery_control_cadence_seconds))
    heartbeat = max(1, int(service.settings.battery_control_heartbeat_interval_seconds))
    running: dict[str, dict] = {}
    skipped: set[str] = set()
    routine_control_running = False
    pending_control_context: str | None = None

    def _instrument(job_id, func):
        async def _run():
            started = time.perf_counter()
            running[job_id] = {"started_at": dt.datetime.now(dt.UTC).isoformat(),
                               "monotonic": started}
            try:
                return await func()
            finally:
                log_job_duration(job_id, (time.perf_counter() - started) * 1000.0)
                if job_id in skipped:
                    value = {"job_id": job_id, "started_at": running[job_id]["started_at"],
                             "ended_at": dt.datetime.now(dt.UTC).isoformat(),
                             "duration_ms": (time.perf_counter() - started) * 1000}
                    logger.info("APScheduler skipped-run recovery: %s", value)
                    record_event(service.store, "scheduler_recovery", value)
                    skipped.discard(job_id)
                running.pop(job_id, None)

        return _run

    async def _collect() -> None:
        try:
            await service.collect_telemetry()
        except Exception:  # pragma: no cover - defensive
            logger.exception("collect_telemetry job failed")

    async def _prices() -> None:
        try:
            await service.refresh_prices()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Pstryk price refresh job failed")
        try:
            await service.refresh_meter_values()
        except Exception:  # pragma: no cover - defensive
            logger.exception("Pstryk meter refresh job failed")

    async def _ev_control() -> None:
        async with ev_pipeline_lock:
            failed = False
            try:
                await service.collect_ev_telemetry()
            except Exception:  # pragma: no cover
                failed = True
                logger.exception("EV telemetry collection failed; attempting fail-safe control")
            try:
                if failed:
                    await service.control_ev_charging(force_off=True)
                else:
                    await service.control_ev_charging()
            except Exception:  # pragma: no cover
                logger.exception("EV control job failed")
        if (
            not failed and not plan_pipeline_lock.locked()
            and service.ev_planning_signature() != last_ev_signature
        ):
            await _plan(bootstrap=False)

    async def _run_battery_control(context: str) -> dict[str, object]:
        nonlocal routine_control_running, pending_control_context
        if routine_control_running:
            pending_control_context = context
            record_event(service.store, "control_deferred", {
                "caller": context, "requested_at": dt.datetime.now(dt.UTC).isoformat(),
                "pending_refresh": True,
            })
            return {"result": "deferred", "pending_refresh": True}
        routine_control_running = True
        try:
            while True:
                pending_control_context = None
                try:
                    # Re-read wall time and authoritative plan/state inside the owner.
                    await service.control_battery()
                except Exception:  # pragma: no cover
                    logger.exception("%s battery control failed; restoring local control", context)
                    try:
                        await service.fallback_battery(f"{context}_exception")
                    except Exception:
                        logger.exception("%s battery control exception fallback failed", context)
                    return {"result": "recovery_attempted"}
                if pending_control_context is None:
                    return {"result": "completed"}
                context = pending_control_context
        finally:
            # No detached drain task: the original caller owns cancellation/shutdown.
            routine_control_running = False
            pending_control_context = None

    async def _battery_control() -> None:
        await _run_battery_control("control_job")

    async def _battery_heartbeat() -> None:
        try:
            await service.publish_battery_heartbeat()
        except Exception:  # pragma: no cover
            logger.exception("battery heartbeat job failed")

    async def _optimise() -> None:
        await _plan(bootstrap=False)

    async def _bootstrap() -> None:
        await _plan(bootstrap=True)

    async def _plan(*, bootstrap: bool) -> None:
        async def prepare() -> None:
            nonlocal last_ev_signature
            if bootstrap:
                await service.bootstrap()
                await service.collect_telemetry()
            async with ev_pipeline_lock:
                await service.collect_ev_telemetry()
                last_ev_signature = service.ev_planning_signature()

        failed = False
        async with plan_pipeline_lock:
            try:
                await service.run_optimise(prepare=prepare)
            except Exception:  # pragma: no cover
                failed = True
                logger.exception("planning job failed; attempting fail-safe control")
        async with ev_pipeline_lock:
            try:
                if failed:
                    await service.control_ev_charging(force_off=True)
                else:
                    await service.control_ev_charging()
            except Exception:  # pragma: no cover
                logger.exception("post-plan EV control failed")
        if not failed:
            await _run_battery_control("post_bootstrap" if bootstrap else "post_optimise")

    # One-shot backfill at startup (no trigger => runs once, immediately) so calibration
    # and the price chart have history right away rather than only after live collection.
    scheduler.add_job(_instrument("bootstrap", _bootstrap), id="bootstrap", max_instances=1)
    scheduler.add_job(
        _instrument("collect", _collect),
        IntervalTrigger(minutes=1),
        id="collect",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=2,
    )
    scheduler.add_job(
        _instrument("ev_control", _ev_control),
        IntervalTrigger(minutes=1),
        id="ev_control",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=2,
    )
    scheduler.add_job(
        _instrument("battery_heartbeat", _battery_heartbeat),
        IntervalTrigger(seconds=heartbeat),
        id="battery_heartbeat",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=2,
    )
    scheduler.add_job(
        _instrument("prices", _prices),
        IntervalTrigger(minutes=15),
        id="prices",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=2,
    )
    scheduler.add_job(
        _instrument("optimise", _optimise),
        CronTrigger(minute="0,15,30,45"),
        id="optimise",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=2,
    )
    scheduler.add_job(
        _instrument("battery_control", _battery_control),
        IntervalTrigger(seconds=cadence),
        id="battery_control",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=2,
    )
    async def _cleanup_history() -> None:
        try:
            service.cleanup_operational_history()
        except Exception:  # pragma: no cover - defensive
            logger.exception("operational history cleanup failed")

    scheduler.add_job(
        _instrument("cleanup_history", _cleanup_history),
        CronTrigger(hour=0, minute=15),
        id="cleanup_history",
        max_instances=1,
    )

    def _scheduler_event(event) -> None:
        if event.code == EVENT_JOB_SUBMITTED:
            delay = max((dt.datetime.now(dt.UTC) - at).total_seconds()
                        for at in event.scheduled_run_times)
            if delay >= 1:
                record_event(service.store, "scheduler_dispatch_delay", {
                    "job_id": event.job_id, "delay_seconds": delay,
                    "scheduled_run_times": [at.isoformat() for at in event.scheduled_run_times],
                })
            return
        if event.code == EVENT_JOB_MISSED:
            event_name = "missed"
        elif event.code == EVENT_JOB_MAX_INSTANCES:
            event_name = "max_instances"
        else:
            event_name = "error"
        logger.warning(
            "APScheduler job event: job_id=%s event=%s scheduled_run_times=%s",
            event.job_id,
            event_name,
            getattr(event, "scheduled_run_times", [getattr(event, "scheduled_run_time", None)]),
        )
        active = running.get(event.job_id, {})
        elapsed = (time.perf_counter() - active["monotonic"]) if active else None
        value = {
            "job_id": event.job_id, "event": event_name,
            "scheduled_run_times": [value.isoformat() for value in getattr(
                event, "scheduled_run_times", [getattr(event, "scheduled_run_time", None)]
            ) if value is not None],
            "run_started_at": active.get("started_at"), "elapsed_seconds": elapsed,
            "cadence_exceeded": elapsed is not None and elapsed > cadence,
            "control": dict(getattr(service, "_battery_activity", {})),
        }
        if event_name == "max_instances":
            skipped.add(event.job_id)
        logger.warning("scheduler overlap evidence: %s", value)
        record_event(service.store, "scheduler_event", value)

    scheduler.add_listener(
        _scheduler_event,
        EVENT_JOB_ERROR | EVENT_JOB_MISSED | EVENT_JOB_MAX_INSTANCES | EVENT_JOB_SUBMITTED,
    )
    return scheduler
