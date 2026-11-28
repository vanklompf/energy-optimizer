"""REST API routes consumed by the SPA (and usable from HA REST sensors as fallback)."""

from __future__ import annotations

import datetime as dt
import inspect
import json

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

from ..battery_reserve import reserve_observation
from ..config import Settings
from ..control_store import (
    DEFAULT_SITE_KEY,
    ensure_controller_state,
    expire_lockout_if_due,
    is_locked_out,
)
from ..diagnostics import provider_health, read_state
from ..service import PLANNING_INCOMPLETE_REASON
from ..store import (
    BatteryActionRow,
    BatteryCommandEvent,
    ControllerLease,
    EvControlStatus,
    EvTelemetry,
    OperationalEvent,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    Store,
    Telemetry,
)
from .serializers import (
    _aware,
    _billing_meter_dict,
    _ev_control_dict,
    _ev_dict,
    _iso,
    _plan_step_dict,
    _price_dict,
    _run_dict,
    _telemetry_dict,
)

router = APIRouter(prefix="/api", tags=["api"])


def _store(request: Request) -> Store:
    return request.app.state.store


def _settings(request: Request) -> Settings:
    return request.app.state.settings


async def _battery_control_status(request: Request, now: dt.datetime) -> dict:
    """Read-only battery controller observability. Does not expose secrets."""
    store = _store(request)
    settings = _settings(request)
    service = request.app.state.service
    with store.session() as session:
        expire_lockout_if_due(session, now=now)
        state = ensure_controller_state(session)
        lockout_active = is_locked_out(session, now=now)
        lease = session.get(ControllerLease, DEFAULT_SITE_KEY)
        last_action = session.execute(
            select(BatteryActionRow).order_by(BatteryActionRow.created_at.desc()).limit(1)
        ).scalar_one_or_none()
        verified_candidates = session.execute(
            select(BatteryActionRow)
            .where(BatteryActionRow.physical_json.is_not(None))
            .order_by(BatteryActionRow.updated_at.desc())
            .limit(20)
        ).scalars()
        last_verified = next(
            (row for row in verified_candidates if _physical_verified(row)), None
        )
        restores = select(BatteryCommandEvent).where(BatteryCommandEvent.phase == "RESTORE")
        latest_restore = session.scalar(restores.order_by(
            BatteryCommandEvent.created_at.desc(), BatteryCommandEvent.event_id.desc(),
        ).limit(1))
        latest_recovery = session.scalar(restores.where(
            func.json_extract(BatteryCommandEvent.physical_json, "$.verified") == 1,
        ).order_by(BatteryCommandEvent.created_at.desc(),
                   BatteryCommandEvent.event_id.desc()).limit(1))

    lease_expires = _aware(lease.expires_at) if lease is not None else None
    lease_held = bool(
        lease is not None
        and lease.owner_id == getattr(service, "controller_owner_id", None)
        and lease_expires is not None
        and lease_expires > now
    )
    heartbeat_at = state.last_heartbeat_at
    heartbeat_age = (
        max(0.0, (now - _aware(heartbeat_at)).total_seconds()) if heartbeat_at else None
    )
    effective = "DISARMED"
    if state.state == "RECOVERY_REQUIRED":
        effective = "RECOVERY_REQUIRED"
    elif lockout_active:
        effective = "LOCKOUT"
    elif settings.mode != "control" or not settings.battery_control_enabled:
        effective = "DRY_RUN"
    else:
        effective = state.state

    intent = None
    if last_action is not None and last_action.intent_json:
        try:
            import json

            intent = json.loads(last_action.intent_json)
        except json.JSONDecodeError:
            intent = {"raw": last_action.intent_json}

    physical = None
    if last_action is not None and last_action.physical_json:
        try:
            import json

            physical = json.loads(last_action.physical_json)
        except json.JSONDecodeError:
            physical = None

    # Display evidence only: authorization continues to make its own live checks.
    observation = getattr(service, "_watchdog_observation", None)
    watchdog_at = observation[0] if observation is not None else None
    watchdog_age = (
        max(0.0, (now - _aware(watchdog_at)).total_seconds()) if watchdog_at else None
    )
    watchdog_stale = (
        watchdog_age is None or watchdog_age > settings.battery_control_heartbeat_expiry_seconds
    )
    watchdog_healthy, watchdog_reason = False, "watchdog_unobserved"
    if observation is not None:
        watchdog_healthy, watchdog_reason = observation[1]
        if watchdog_stale:
            watchdog_healthy, watchdog_reason = False, "watchdog_observation_stale"

    active_action = await _active_action_status(service, now)
    if active_action is None:
        intent = None

    return {
        "mode": settings.mode,
        "battery_control_enabled": settings.battery_control_enabled,
        "export_enabled": settings.battery_export_enabled,
        "grid_charge_enabled": settings.battery_control_grid_charge_enabled,
        "charge_strategy": settings.battery_control_charge_strategy,
        "pv_first_verified": settings.battery_control_pv_first_verified,
        "pv_first_night_verified": settings.battery_control_pv_first_night_verified,
        "reserve_policy": {
            "operating_reserve_pct": settings.battery_soc_min_pct,
            "native_discharge_cutoff_pct": 0.0,
            "backup_soc_entity": settings.battery_control_backup_soc_entity or None,
            "backup_soc": reserve_observation(
                getattr(service, "_backup_reserve_state", None), settings, now,
            ) if settings.battery_control_backup_soc_entity else None,
        },
        "effective_state": effective,
        "controller_state": state.state,
        "current_failure": (
            {"reason": state.lockout_reason or (
                latest_restore.error_code if latest_restore else "local_recovery_unverified"
            ), "observed_at": _iso(state.updated_at),
             "action_id": latest_restore.action_id if latest_restore else None}
            if state.state == "RECOVERY_REQUIRED" or lockout_active else None
        ),
        "latest_verified_recovery": (
            {"event_id": latest_recovery.event_id, "action_id": latest_recovery.action_id,
             "verified_at": _iso(latest_recovery.created_at), "scope": "historical_recovery"}
            if latest_recovery else None
        ),
        "lease": {
            "held": lease_held,
            "owner_id": lease.owner_id if lease else None,
            "expires_at": lease_expires.isoformat() if lease_expires else None,
            "self_owner_id": getattr(service, "controller_owner_id", None),
        },
        "watchdog_healthy": watchdog_healthy,
        "watchdog_reason": watchdog_reason,
        "watchdog_observed_at": _iso(watchdog_at),
        "watchdog_age_seconds": watchdog_age,
        "watchdog_stale": watchdog_stale,
        "mqtt_configured": bool(settings.mqtt_enabled and settings.mqtt_host),
        "mqtt_connected": bool(service._mqtt is not None and service._mqtt.connected),
        "mqtt_heartbeat_published": bool(
            service._mqtt is not None and service._mqtt.heartbeat_published
        ),
        "heartbeat_age_seconds": heartbeat_age,
        "heartbeat_expiry_seconds": settings.battery_control_heartbeat_expiry_seconds,
        "current_intent": intent,
        "steady_state": "LOCAL_MSC",
        "active_action": active_action,
        "last_action": _action_dict(last_action),
        "last_verified_action": _action_dict(last_verified),
        "last_fallback_at": (
            _aware(state.last_fallback_at).isoformat() if state.last_fallback_at else None
        ),
        "last_fallback_verified": bool(state.last_fallback_verified),
        "lockout": {
            "active": lockout_active or state.state == "RECOVERY_REQUIRED",
            "until": (
                _aware(state.lockout_until).isoformat() if state.lockout_until else None
            ),
            "reason": state.lockout_reason,
        },
        "physical_verification": physical,
    }


async def _active_action_status(service: object, now: dt.datetime) -> dict | None:
    """Adapt to either controller lifecycle API used during the parallel refactor."""
    for name in ("active_action_status", "current_action_status"):
        getter = getattr(service, name, None)
        if not callable(getter):
            continue
        try:
            value = getter(now)
        except TypeError:
            value = getter()
        if inspect.isawaitable(value):
            value = await value
        return _status_dict(value)
    return _status_dict(getattr(service, "active_action", None))


def _status_dict(value: object) -> dict | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    data = getattr(value, "__dict__", None)
    if isinstance(data, dict):
        return {
            key: item.isoformat() if isinstance(item, dt.datetime) else item
            for key, item in data.items()
            if not key.startswith("_")
        }
    return None


def _action_dict(action: BatteryActionRow | None) -> dict | None:
    if action is None:
        return None
    blockers = None
    physical = None
    intent = None
    if action.blockers_json:
        try:
            blockers = json.loads(action.blockers_json)
        except json.JSONDecodeError:
            blockers = [action.blockers_json]
    if action.physical_json:
        try:
            physical = json.loads(action.physical_json)
        except json.JSONDecodeError:
            physical = None
    if action.intent_json:
        try:
            intent = json.loads(action.intent_json)
        except json.JSONDecodeError:
            intent = {"raw": action.intent_json}
    return {
        "command_id": action.action_id,
        "action_id": action.action_id,
        "created_at": _aware(action.created_at).isoformat(),
        "updated_at": _aware(action.updated_at).isoformat(),
        "source_run_id": action.source_run_id,
        "interval_start": _aware(action.interval_start).isoformat(),
        "interval_end": _aware(action.interval_end).isoformat(),
        "kind": action.kind,
        "status": action.status,
        "authorization_allowed": action.authorization_allowed,
        "intent": intent,
        "blockers": blockers,
        "observed_state": action.observed_state,
        "physical_verification": physical,
        "result": action.status.lower(),
        "error_code": action.error_code,
        "latency_ms": action.latency_ms,
        "requested_power_kw": action.requested_power_kw,
        "target_energy_kwh": action.target_energy_kwh,
        "delivered_energy_kwh": action.delivered_energy_kwh,
        "cutoff_soc_pct": action.cutoff_soc_pct,
        "attempt_count": action.attempt_count,
        "reason": action.reason,
        "failure_reason": action.failure_reason,
        "current_failure_reason": (
            action.failure_reason if action.status == "RECOVERY_REQUIRED" else None
        ),
        "failure_scope": "historical" if action.status != "RECOVERY_REQUIRED" else "current",
        "terminal_at": _iso(action.terminal_at),
    }


def _physical_verified(action: BatteryActionRow) -> bool:
    if not action.physical_json:
        return False
    try:
        physical = json.loads(action.physical_json)
    except json.JSONDecodeError:
        return False
    return isinstance(physical, dict) and physical.get("verified") is True


@router.get("/status")
async def get_status(request: Request) -> dict:
    store = _store(request)
    settings = _settings(request)
    now = dt.datetime.now(tz=dt.UTC)
    floor = now.replace(minute=0, second=0, microsecond=0)
    with store.session() as session:
        telem = session.execute(
            select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
        ).scalar_one_or_none()
        price = session.execute(
            select(Price).where(Price.interval_start == floor)
        ).scalar_one_or_none()
        last_run = session.execute(
            select(Run).order_by(Run.ts.desc()).limit(1)
        ).scalar_one_or_none()
        ev = session.execute(
            select(EvTelemetry).order_by(EvTelemetry.ts.desc()).limit(1)
        ).scalar_one_or_none()
        ev_control = session.get(EvControlStatus, "current")
        billing_meter = session.execute(
            select(PstrykMeterInterval).order_by(PstrykMeterInterval.interval_start.desc()).limit(1)
        ).scalar_one_or_none()
    return {
        "mode": settings.mode,
        "control_enabled": settings.battery_actuation_live,
        "now": now.isoformat(),
        "telemetry": _telemetry_dict(telem, settings, now),
        "current_price": _price_dict(price),
        "billing_meter": _billing_meter_dict(billing_meter),
        "last_run": _run_dict(last_run),
        "planning_in_progress": request.app.state.service._planning_in_progress,
        "ev": _ev_dict(ev, settings, now),
        "ev_control": _ev_control_dict(
            ev_control,
            settings,
            override_active=request.app.state.service.ev_charge_to_100_active,
            now=now,
            commitment=(
                json.loads(last_run.safety or "{}").get("ev_commitment") if last_run else None
            ),
        ),
        "battery_control": await _battery_control_status(request, now),
        "capabilities": request.app.state.service.capability_status(),
        "providers": provider_health(
            store, now, price_horizon_hours=settings.optimise_horizon_hours,
            minimum_price_hours=settings.optimise_min_price_hours,
        ),
    }


@router.get("/control/actions")
def get_control_actions(request: Request, limit: int = 20) -> dict:
    """Recent battery control audit history (read-only)."""
    store = _store(request)
    limit = max(1, min(limit, 200))
    with store.session() as session:
        rows = (
            session.execute(
                select(BatteryActionRow)
                .order_by(BatteryActionRow.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
    return {"actions": [_action_dict(row) for row in rows]}


@router.get("/control/events")
def get_control_events(
    request: Request, action_id: str | None = None, before: str | None = None,
    limit: int = 100,
) -> dict:
    """Stable newest-first cursor pagination, including unowned recovery attempts."""
    limit = max(1, min(limit, 200))
    with _store(request).session() as session:
        stmt = select(BatteryCommandEvent)
        if action_id is not None:
            stmt = stmt.where(BatteryCommandEvent.action_id == action_id)
        if before is not None:
            cursor = session.get(BatteryCommandEvent, before)
            if cursor is None:
                raise HTTPException(400, "unknown event cursor")
            stmt = stmt.where(
                (BatteryCommandEvent.created_at < cursor.created_at)
                | ((BatteryCommandEvent.created_at == cursor.created_at)
                   & (BatteryCommandEvent.event_id < cursor.event_id))
            )
        rows = list(session.scalars(stmt.order_by(
            BatteryCommandEvent.created_at.desc(), BatteryCommandEvent.event_id.desc()
        ).limit(limit + 1)))
    return {
        "events": [{"event_id": row.event_id, "action_id": row.action_id,
                    "created_at": _iso(row.created_at), "phase": row.phase,
                    "reason": row.reason, "error_code": row.error_code,
                    "latency_ms": row.latency_ms,
                    "evidence": json.loads(row.physical_json) if row.physical_json else None}
                   for row in rows[:limit]],
        "next_cursor": rows[limit - 1].event_id if len(rows) > limit else None,
    }


@router.get("/diagnostics")
def get_diagnostics(request: Request, before: int | None = None, limit: int = 100) -> dict:
    limit = max(1, min(limit, 200))
    store = _store(request)
    with store.session() as session:
        stmt = select(OperationalEvent)
        if before is not None:
            stmt = stmt.where(OperationalEvent.id < before)
        rows = list(session.scalars(stmt.order_by(OperationalEvent.id.desc()).limit(limit + 1)))
    return {
        "providers": provider_health(store),
        "solver_episode": read_state(store, "solver_episode"),
        "events": [{"id": row.id, "at": _iso(row.ts), "kind": row.kind,
                    "evidence": json.loads(row.payload)} for row in rows[:limit]],
        "next_cursor": rows[limit - 1].id if len(rows) > limit else None,
    }


@router.get("/activity")
def get_activity(request: Request) -> dict:
    """Recorded measurements and issues for the dashboard's trailing 24 hours."""
    now = dt.datetime.now(tz=dt.UTC)
    start = now - dt.timedelta(hours=24)
    issue_titles = {
        "provider_failure": "Provider refresh failed",
        "scheduler_event": "Scheduled job interrupted",
    }
    with _store(request).session() as session:
        samples = [
            {
                "at": _iso(row.ts),
                "stale": row.stale,
                "grid_import_kw": row.grid_import_kw,
                "grid_export_kw": row.grid_export_kw,
                "battery_charge_kw": row.batt_charge_kw,
                "battery_discharge_kw": row.batt_discharge_kw,
                "soc_pct": row.soc_pct,
                "pv_kw": row.pv_kw,
                "load_kw": row.load_kw,
            }
            for row in session.scalars(
                select(Telemetry).where(Telemetry.ts.between(start, now)).order_by(Telemetry.ts)
            )
        ]
        ev_samples = [
            {"at": _iso(row.ts), "stale": row.stale, "power_kw": row.power_kw}
            for row in session.scalars(
                select(EvTelemetry)
                .where(EvTelemetry.ts.between(start, now))
                .order_by(EvTelemetry.ts)
            )
        ] if _settings(request).ev_control_enabled else []
        issues = []
        for event in session.scalars(select(OperationalEvent).where(
            OperationalEvent.ts.between(start, now), OperationalEvent.kind.in_(issue_titles)
        )):
            evidence = json.loads(event.payload)
            detail = ": ".join(
                str(evidence[key]) for key in ("provider", "error", "job_id", "event", "reason")
                if evidence.get(key)
            )
            issues.append({
                "at": _iso(event.ts), "title": issue_titles[event.kind], "detail": detail,
            })
        for command in session.scalars(select(BatteryCommandEvent).where(
            BatteryCommandEvent.created_at.between(start, now),
            BatteryCommandEvent.error_code.is_not(None),
        )):
            issues.append({
                "at": _iso(command.created_at),
                "title": f"Battery control: {command.phase.lower()}",
                "detail": command.error_code,
            })
        for run in session.scalars(select(Run).where(
            Run.ts.between(start, now), Run.status != "ok",
            Run.reason.is_distinct_from(PLANNING_INCOMPLETE_REASON),
        )):
            issues.append({
                "at": _iso(run.ts),
                "title": f"Plan: {run.status.replace('_', ' ')}",
                "detail": run.reason,
            })
    return {
        "start": start.isoformat(),
        "now": now.isoformat(),
        "samples": samples,
        "ev_samples": ev_samples,
        "issues": sorted(issues, key=lambda issue: issue["at"] or ""),
    }


@router.get("/prices")
def get_prices(request: Request, past_hours: int = 12, future_hours: int = 24) -> dict:
    """Hourly prices in a window around now for the dashboard chart. Past hours are actual;
    future hours are day-ahead where published (source ``api``) or padded (``forecast``)."""
    store = _store(request)
    now = dt.datetime.now(tz=dt.UTC)
    floor = now.replace(minute=0, second=0, microsecond=0)
    past_hours = max(0, min(past_hours, 168))
    future_hours = max(0, min(future_hours, 168))
    start = floor - dt.timedelta(hours=past_hours)
    end = floor + dt.timedelta(hours=future_hours + 1)
    with store.session() as session:
        rows = (
            session.execute(
                select(Price)
                .where(Price.interval_start >= start)
                .where(Price.interval_start < end)
                .order_by(Price.interval_start)
            )
            .scalars()
            .all()
        )
    prices = [_price_dict(p) for p in rows if p.buy_gross is not None]
    return {"now": now.isoformat(), "current_hour": _iso(floor), "prices": prices}


@router.get("/plan")
def get_plan(request: Request) -> dict:
    store = _store(request)
    settings = _settings(request)
    with store.session() as session:
        last_run = session.execute(
            select(Run).order_by(Run.ts.desc()).limit(1)
        ).scalar_one_or_none()
        if last_run is None:
            return {"run": None, "steps": []}
        steps = (
            session.execute(
                select(PlanStep)
                .where(PlanStep.run_id == last_run.run_id)
                .order_by(PlanStep.interval_start)
            )
            .scalars()
            .all()
        )
        run_dict = _run_dict(last_run)
        step_dicts = [
            _plan_step_dict(
                step,
                eta_charge=settings.eta_charge,
                eta_discharge=settings.eta_discharge,
            )
            for step in steps
        ]
    return {"run": run_dict, "steps": step_dicts}


@router.get("/runs")
def get_runs(request: Request, date: str | None = None) -> dict:
    store = _store(request)
    with store.session() as session:
        stmt = select(Run).order_by(Run.ts.desc())
        if date:
            try:
                day = dt.date.fromisoformat(date)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="invalid date") from exc
            start = dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)
            end = start + dt.timedelta(days=1)
            stmt = stmt.where(Run.ts >= start).where(Run.ts < end)
        rows = session.execute(stmt.limit(500)).scalars().all()
        runs = [_run_dict(r) for r in rows]
    return {"runs": runs}
