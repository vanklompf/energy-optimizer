"""REST API routes consumed by the SPA (and usable from HA REST sensors as fallback)."""

from __future__ import annotations

import datetime as dt
import inspect
import json

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from ..config import Settings
from ..control_store import (
    DEFAULT_SITE_KEY,
    ensure_controller_state,
    expire_lockout_if_due,
    is_locked_out,
)
from ..shadow_observation import ShadowAction, TelemetrySample, observe_shadow_action
from ..store import (
    BatteryActionRow,
    ControlAction,
    ControllerLease,
    DailyReport,
    EvControlStatus,
    EvPlanStep,
    EvTelemetry,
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
    """Read-only battery controller observability. Never exposes arm tokens or secrets."""
    store = _store(request)
    settings = _settings(request)
    service = request.app.state.service
    gates_ok = settings.battery_actuation_live
    with store.session() as session:
        expire_lockout_if_due(session, now=now)
        state = ensure_controller_state(session)
        lockout_active = is_locked_out(session, now=now)
        lease = session.get(ControllerLease, DEFAULT_SITE_KEY)
        last_action = session.execute(
            select(ControlAction).order_by(ControlAction.created_at.desc()).limit(1)
        ).scalar_one_or_none()
        verified_candidates = session.execute(
            select(ControlAction)
            .where(
                ControlAction.result.in_(
                    ("active", "completed", "cancelled", "failed", "aborted")
                )
            )
            .order_by(ControlAction.updated_at.desc())
            .limit(20)
        ).scalars()
        last_verified = next(
            (row for row in verified_candidates if _physical_verified(row)), None
        )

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
    elif gates_ok:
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

    watchdog_healthy, watchdog_reason = await service._watchdog_health(now)

    active_action = await _active_action_status(service, now)
    if active_action is None:
        intent = None

    return {
        "mode": settings.mode,
        "battery_control_enabled": settings.battery_control_enabled,
        "export_enabled": settings.battery_export_enabled,
        "grid_charge_enabled": settings.battery_control_grid_charge_enabled,
        "gates_ok": gates_ok,
        "effective_state": effective,
        "controller_state": state.state,
        "lease": {
            "held": lease_held,
            "owner_id": lease.owner_id if lease else None,
            "expires_at": lease_expires.isoformat() if lease_expires else None,
            "self_owner_id": getattr(service, "controller_owner_id", None),
        },
        "watchdog_healthy": watchdog_healthy,
        "watchdog_reason": watchdog_reason,
        "heartbeat_age_seconds": heartbeat_age,
        "heartbeat_expiry_seconds": settings.battery_control_heartbeat_expiry_seconds,
        "current_intent": intent,
        "steady_state": "LOCAL_MSC",
        "active_action": active_action,
        "last_action": _control_action_dict(last_action),
        "last_verified_action": _control_action_dict(last_verified),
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


def _control_action_dict(action: ControlAction | None) -> dict | None:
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
        "command_id": action.command_id,
        "created_at": _aware(action.created_at).isoformat(),
        "updated_at": _aware(action.updated_at).isoformat(),
        "source_run_id": action.source_run_id,
        "interval_start": (
            _aware(action.interval_start).isoformat() if action.interval_start else None
        ),
        "authorization_allowed": action.authorization_allowed,
        "intent": intent,
        "blockers": blockers,
        "requested_state": action.requested_state,
        "observed_state": action.observed_state,
        "physical_verification": physical,
        "result": action.result,
        "error_code": action.error_code,
        "latency_ms": action.latency_ms,
    }


def _physical_verified(action: ControlAction) -> bool:
    if not action.physical_json:
        return False
    try:
        physical = json.loads(action.physical_json)
    except json.JSONDecodeError:
        return False
    return isinstance(physical, dict) and physical.get("verified") is True


def _battery_action_dict(action: BatteryActionRow) -> dict:
    return {
        "action_id": action.action_id,
        "created_at": _aware(action.created_at).isoformat(),
        "updated_at": _aware(action.updated_at).isoformat(),
        "source_run_id": action.source_run_id,
        "interval_start": _aware(action.interval_start).isoformat(),
        "interval_end": _aware(action.interval_end).isoformat(),
        "kind": action.kind,
        "status": action.status,
        "requested_power_kw": action.requested_power_kw,
        "target_energy_kwh": action.target_energy_kwh,
        "delivered_energy_kwh": action.delivered_energy_kwh,
        "cutoff_soc_pct": action.cutoff_soc_pct,
        "attempt_count": action.attempt_count,
        "reason": action.reason,
        "failure_reason": action.failure_reason,
        "terminal_at": _iso(action.terminal_at),
    }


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
        "telemetry": _telemetry_dict(telem),
        "current_price": _price_dict(price),
        "billing_meter": _billing_meter_dict(billing_meter),
        "last_run": _run_dict(last_run),
        "ev": _ev_dict(ev, settings),
        "ev_control": _ev_control_dict(
            ev_control,
            settings,
            override_active=request.app.state.service.ev_charge_to_100_active,
        ),
        "battery_control": await _battery_control_status(request, now),
    }


@router.get("/control/actions")
def get_control_actions(request: Request, limit: int = 20) -> dict:
    """Recent battery control audit history (read-only)."""
    store = _store(request)
    limit = max(1, min(limit, 200))
    with store.session() as session:
        rows = (
            session.execute(
                select(ControlAction).order_by(ControlAction.created_at.desc()).limit(limit)
            )
            .scalars()
            .all()
        )
        battery_actions = (
            session.execute(
                select(BatteryActionRow)
                .order_by(BatteryActionRow.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
    return {
        "actions": [_control_action_dict(row) for row in rows],
        "battery_actions": [_battery_action_dict(row) for row in battery_actions],
    }


@router.get("/control/shadow-observations")
def get_shadow_observations(request: Request, limit: int = 96) -> dict:
    """Compare completed shadow intents with later passive Sigen telemetry.

    This endpoint is evidence for Stage B only. It never makes a Home Assistant
    request, sends an MQTT command, or treats a local-EMS match as actuation proof.
    """
    store = _store(request)
    settings = _settings(request)
    now = dt.datetime.now(tz=dt.UTC)
    limit = max(1, min(limit, 500))
    with store.session() as session:
        actions = (
            session.execute(
                select(ControlAction)
                .where(ControlAction.result == "shadow")
                .where(ControlAction.interval_start.is_not(None))
                .order_by(ControlAction.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        observations = []
        for action in actions:
            if action.interval_start is None:
                continue
            start = _aware(action.interval_start)
            end = start + dt.timedelta(hours=settings.step_hours)
            if end > now or not action.intent_json:
                continue
            try:
                intent = json.loads(action.intent_json)
            except json.JSONDecodeError:
                continue
            if not intent.get("shadow"):
                continue
            telemetry = (
                session.execute(
                    select(Telemetry)
                    .where(Telemetry.ts >= start)
                    .where(Telemetry.ts < end)
                    .where(Telemetry.stale.is_(False))
                    .order_by(Telemetry.ts)
                )
                .scalars()
                .all()
            )
            observation = observe_shadow_action(
                ShadowAction(
                    command_id=action.command_id,
                    interval_start=start,
                    dt_hours=settings.step_hours,
                    direction=str(intent.get("direction", "IDLE")),
                    requested_power_kw=float(intent.get("requested_power_kw", 0.0)),
                ),
                [
                    TelemetrySample(
                        ts=_aware(sample.ts),
                        batt_charge_kw=sample.batt_charge_kw,
                        batt_discharge_kw=sample.batt_discharge_kw,
                    )
                    for sample in telemetry
                ],
            )
            observations.append(
                {
                    "command_id": observation.command_id,
                    "source_run_id": action.source_run_id,
                    "interval_start": start.isoformat(),
                    "planned_direction": str(intent.get("direction", "IDLE")),
                    "requested_power_kw": float(intent.get("requested_power_kw", 0.0)),
                    "status": observation.status,
                    "actual_direction": observation.actual_direction,
                    "average_battery_kw": observation.average_battery_kw,
                    "sample_count": observation.sample_count,
                }
            )
    return {"observations": observations}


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
        ev_steps = (
            session.execute(select(EvPlanStep).where(EvPlanStep.run_id == last_run.run_id))
            .scalars()
            .all()
        )
        ev_by_start = {_aware(step.interval_start): step for step in ev_steps}
        run_dict = _run_dict(last_run)
        step_dicts = [
            _plan_step_dict(
                step,
                ev_by_start.get(_aware(step.interval_start)),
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


@router.get("/reports/daily")
def get_daily_reports(request: Request) -> dict:
    store = _store(request)
    with store.session() as session:
        rows = (
            session.execute(select(DailyReport).order_by(DailyReport.date.desc()).limit(365))
            .scalars()
            .all()
        )
        reports = [
            {c.name: getattr(r, c.name) for c in DailyReport.__table__.columns} for r in rows
        ]
    return {"reports": reports}
