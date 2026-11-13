"""Small durable operational summaries. Never store credentials or provider payloads."""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

import httpx

from .store import OperationalEvent, OperationalState, Store, utcnow

logger = logging.getLogger(__name__)


def error_code(exc: Exception) -> str:
    cause = exc.__cause__ or exc
    return (f"http_{cause.response.status_code}" if isinstance(cause, httpx.HTTPStatusError)
            else type(cause).__name__)


def read_state(store: Store, key: str) -> dict[str, Any]:
    with store.session() as session:
        row = session.get(OperationalState, key)
        return json.loads(row.payload) if row else {}


def write_state(store: Store, key: str, value: dict[str, Any]) -> None:
    with store.diagnostic_session() as session:
        session.merge(OperationalState(key=key, payload=json.dumps(value, allow_nan=False)))


def record_event(store: Store, kind: str, value: dict[str, Any]) -> None:
    try:
        with store.diagnostic_session() as session:
            session.add(OperationalEvent(kind=kind, payload=json.dumps(value, allow_nan=False)))
    except Exception:
        logger.exception("operational event persistence failed: kind=%s", kind)


def provider_result(
    store: Store, provider: str, *, error: str | None = None,
    coverage: list[str] | None = None, now: dt.datetime | None = None,
) -> None:
    """One result per refresh, rather than per transport retry."""
    try:
        now = now or utcnow()
        key = f"provider:{provider}"
        state = read_state(store, key)
        failures = int(state.get("consecutive_failures", 0))
        state.update(last_attempt=now.isoformat(), last_error=error)
        if error is not None:
            state["consecutive_failures"] = failures + 1
            if not failures:
                state["failure_started_at"] = now.isoformat()
                record_event(store, "provider_failure", {"provider": provider, "error": error})
        else:
            state.update(last_success=now.isoformat(), consecutive_failures=0,
                         coverage=sorted(coverage or []))
            if failures:
                state["recovered_at"] = now.isoformat()
                record_event(store, "provider_recovered", {
                    "provider": provider, "failed_refreshes": failures,
                    "started_at": state.get("failure_started_at"), "ended_at": now.isoformat(),
                })
        write_state(store, key, state)
    except Exception:
        logger.exception("provider health persistence failed: provider=%s", provider)


def provider_health(
    store: Store, now: dt.datetime | None = None, *, price_horizon_hours: int | None = None,
    minimum_price_hours: float = 0,
) -> dict[str, Any]:
    now = now or utcnow()
    with store.session() as session:
        from sqlalchemy import select

        rows = list(session.scalars(select(OperationalState).where(
            OperationalState.key.startswith("provider:")
        )))
    result = {}
    for row in rows:
        state = json.loads(row.payload)
        success = state.get("last_success")
        state["age_seconds"] = ((now - dt.datetime.fromisoformat(success)).total_seconds()
                                if success else None)
        coverage = state.pop("coverage", [])
        hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
        state.update(coverage_start=min(coverage) if coverage else None,
                     coverage_end=max(coverage) if coverage else None,
                     interval_count=len(coverage), current_interval_covered=hour in coverage)
        state["data_state"] = (
            "unknown" if not success else "cached" if state["consecutive_failures"] else "fresh"
        )
        is_pv = row.key.startswith("provider:forecast_solar:")
        expired = False
        if is_pv:
            from .forecast.pv import FRESH_CACHE_SECONDS, MAX_CACHE_SECONDS

            cache = read_state(store, row.key.replace("provider:forecast_solar:", "pv_cache:"))
            state.update(next_fetch=cache.get("next_fetch"), retry_reason=cache.get("retry_reason"),
                         cache_max_age_seconds=MAX_CACHE_SECONDS)
            expired = (
                state["age_seconds"] is None or not 0 <= state["age_seconds"] <= MAX_CACHE_SECONDS
            )
            state["confidence"] = (
                "low_confidence" if expired else "cached"
                if state["age_seconds"] > FRESH_CACHE_SECONDS else "ok"
            )
            if state["confidence"] == "cached":
                state["data_state"] = "cached"
        if expired:
            state["data_state"] = "stale" if success else "unknown"
        state["current_data_usable"] = bool(hour in coverage and not expired)
        state["refresh_state"] = (
            "unknown" if not state.get("last_attempt") else
            "failed" if state.get("last_error") else "succeeded"
        )
        result[row.key.removeprefix("provider:")] = state
    if price_horizon_hours is not None:
        from sqlalchemy import select

        from .store import Price

        floor = now.replace(minute=0, second=0, microsecond=0)
        end = floor + dt.timedelta(hours=price_horizon_hours)
        with store.session() as session:
            cached = list(session.scalars(select(Price).where(
                Price.interval_start >= floor, Price.interval_start < end,
                Price.buy_gross.is_not(None),
            )))
        available = {p.interval_start.replace(tzinfo=dt.UTC) for p in cached}
        missing = [floor + dt.timedelta(hours=i) for i in range(price_horizon_hours)
                   if floor + dt.timedelta(hours=i) not in available]
        contiguous = 0
        while floor + dt.timedelta(hours=contiguous) in available:
            contiguous += 1
        prices = result.setdefault("pstryk_prices", {"refresh_state": "unknown"})
        prices["planning_coverage"] = {
            "start": floor.isoformat(), "end": end.isoformat(),
            "requested_hours": price_horizon_hours, "covered_hours": len(available),
            "contiguous_hours": contiguous, "complete": not missing,
            "minimum_required_hours": minimum_price_hours,
            "minimum_covered": contiguous >= minimum_price_hours and contiguous > 0,
            "missing_intervals": [value.isoformat() for value in missing],
        }
    return result


def solver_result(
    store: Store, run_id: str, *, status: str, actionable: bool,
    diagnostics: dict[str, object], replay: dict[str, Any],
) -> None:
    """Keep an episode open until an optimal actionable plan returns."""
    try:
        state = read_state(store, "solver_episode")
        stages = diagnostics.get("stages", [])
        timed_out = status == "feasible_timeout"
        if isinstance(stages, list):
            timed_out = timed_out or any(
                stage.get("termination") == "time_limit" for stage in stages
            )
        now = utcnow().isoformat()
        if timed_out:
            if not state.get("active"):
                state = {"active": True, "started_at": now, "first_run_id": run_id,
                         "count": 0}
            state["count"] += 1
            state.update(last_run_id=run_id, last_timeout_at=now)
            # One bounded, normalized replay snapshot, never returned by the API.
            write_state(store, "solver_replay", {"run_id": run_id, **replay})
            record_event(store, "solver_timeout", {
                "run_id": run_id, "episode_start": state["started_at"],
                "count": state["count"], "status": status, "diagnostics": diagnostics,
            })
        if state.get("active") and actionable:
            state.update(active=False, ended_at=now, recovery_run_id=run_id,
                         recovery_scope=diagnostics.get("optimality_scope"))
            record_event(store, "solver_recovered", state)
        if state:
            write_state(store, "solver_episode", state)
    except Exception:
        logger.exception("solver episode persistence failed")
