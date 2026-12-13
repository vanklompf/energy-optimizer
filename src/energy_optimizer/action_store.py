"""Atomic persistence operations for bounded battery actions."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import asdict, is_dataclass
from typing import cast

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from .action_domain import (
    IN_FLIGHT_STATUSES,
    TERMINAL_STATUSES,
    ActionSample,
    ActionSpec,
    ActionStatus,
    can_transition,
    integrated_energy_kwh,
)
from .store import BatteryActionRow, BatteryCommandEvent, utcnow


def create_for_interval(session: Session, spec: ActionSpec) -> tuple[BatteryActionRow, bool]:
    """Claim an interval; an action that has started or ended keeps its claim."""
    action_id = str(uuid.uuid4())
    stmt = sqlite_insert(BatteryActionRow).values(
        action_id=action_id,
        interval_start=spec.interval_start,
        interval_end=spec.interval_end,
        source_run_id=spec.source_run_id,
        kind=spec.kind.value,
        status=ActionStatus.QUEUED.value,
        requested_power_kw=spec.requested_power_kw,
        target_energy_kwh=spec.target_energy_kwh,
        cutoff_soc_pct=spec.cutoff_soc_pct,
        intent_json=_safe_json({"charge_mode": spec.charge_mode}),
        delivered_energy_kwh=0.0,
        attempt_count=0,
        created_at=utcnow(),
        updated_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=[BatteryActionRow.interval_start])
    result = cast(CursorResult, session.execute(stmt))
    session.flush()
    row = session.execute(
        select(BatteryActionRow).where(BatteryActionRow.interval_start == spec.interval_start)
    ).scalar_one()
    return row, result.rowcount == 1


def release_unattempted_claim(session: Session, action_id: str) -> bool:
    """Release a provisional slot claim before any command attempt."""
    result = cast(CursorResult, session.execute(
        delete(BatteryActionRow).where(
            BatteryActionRow.action_id == action_id,
            BatteryActionRow.status == ActionStatus.QUEUED.value,
            BatteryActionRow.attempt_count == 0,
        )
    ))
    return result.rowcount == 1


def get_in_flight(session: Session) -> BatteryActionRow | None:
    return session.execute(
        select(BatteryActionRow)
        .where(BatteryActionRow.status.in_([status.value for status in IN_FLIGHT_STATUSES]))
        .order_by(BatteryActionRow.created_at)
        .limit(1)
    ).scalar_one_or_none()


def transition(
    session: Session,
    action_id: str,
    *,
    expected: ActionStatus,
    target: ActionStatus,
    now: dt.datetime | None = None,
    reason: str | None = None,
    failure_reason: str | None = None,
    restore_terminal_status: ActionStatus | None = None,
) -> bool:
    if not can_transition(expected, target):
        raise ValueError(f"invalid action transition {expected.value}->{target.value}")
    now = now or utcnow()
    values: dict[str, object] = {"status": target.value, "updated_at": now}
    if reason is not None:
        values["reason"] = reason
    if failure_reason is not None:
        values["failure_reason"] = failure_reason
    if restore_terminal_status is not None:
        if restore_terminal_status not in TERMINAL_STATUSES:
            raise ValueError("restore terminal status must be terminal")
        values["restore_terminal_status"] = restore_terminal_status.value
    if target is ActionStatus.STARTING:
        values.update(started_at=now, attempt_count=BatteryActionRow.attempt_count + 1)
    elif target is ActionStatus.ACTIVE:
        values["active_at"] = now
    elif target is ActionStatus.RESTORING_LOCAL:
        values["restore_started_at"] = now
    elif target in TERMINAL_STATUSES:
        values["terminal_at"] = now
    result = cast(
        CursorResult,
        session.execute(
            update(BatteryActionRow)
            .where(BatteryActionRow.action_id == action_id)
            .where(BatteryActionRow.status == expected.value)
            .values(**values)
        ),
    )
    session.flush()
    return result.rowcount == 1


def record_sample(session: Session, action_id: str, sample: ActionSample) -> BatteryActionRow:
    row = session.get(BatteryActionRow, action_id)
    if row is None:
        raise ValueError("action not found")
    if row.last_sample_at is not None and sample.sampled_at <= _aware(row.last_sample_at):
        return row
    row.delivered_energy_kwh += integrated_energy_kwh(
        previous_at=(
            _aware(row.last_sample_at)
            if row.last_sample_at
            else (_aware(row.active_at) if row.active_at else None)
        ),
        sampled_at=sample.sampled_at,
        power_kw=sample.power_kw,
    )
    if row.initial_soc_pct is None:
        row.initial_soc_pct = sample.soc_pct
    row.last_soc_pct = sample.soc_pct
    row.last_power_kw = sample.power_kw
    row.last_sample_at = sample.sampled_at
    row.updated_at = sample.sampled_at
    return row


def record_authorization(
    session: Session,
    action_id: str,
    *,
    intent: object,
    allowed: bool,
    blockers: list[str] | tuple[str, ...],
) -> BatteryActionRow:
    """Commit redacted command intent before any external write."""
    row = session.get(BatteryActionRow, action_id)
    if row is None:
        raise ValueError("action not found")
    row.intent_json = _safe_json(intent)
    row.authorization_allowed = allowed
    row.blockers_json = _safe_json(list(blockers))
    row.updated_at = utcnow()
    session.flush()
    return row


def record_outcome(
    session: Session,
    action_id: str | None,
    *,
    phase: str,
    observed_state: str | None,
    physical: object | None,
    reason: str | None = None,
    error_code: str | None = None,
    latency_ms: float | None = None,
) -> BatteryActionRow | None:
    """Append physical evidence and update the action's latest-outcome summary."""
    physical_json = _safe_json(physical)
    session.add(
        BatteryCommandEvent(
            event_id=str(uuid.uuid4()),
            action_id=action_id,
            phase=phase,
            reason=reason,
            observed_state=observed_state,
            physical_json=physical_json,
            error_code=error_code,
            latency_ms=latency_ms,
        )
    )
    row = session.get(BatteryActionRow, action_id) if action_id is not None else None
    if row is None:
        return None
    row.observed_state = observed_state
    row.physical_json = physical_json
    row.error_code = error_code
    row.latency_ms = latency_ms
    row.updated_at = utcnow()
    return row


def record_diagnostic(session: Session, action_id: str | None, event: dict[str, object]) -> None:
    """Append a phase observation without overwriting the action outcome summary."""
    session.add(BatteryCommandEvent(
        event_id=str(uuid.uuid4()), action_id=action_id, phase="DIAGNOSTIC",
        physical_json=_safe_json(event),
    ))


def _aware(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _safe_json(value: object | None) -> str | None:
    if value is None:
        return None
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    text = json.dumps(value, default=str, sort_keys=True)
    lowered = text.lower()
    for needle in ("bearer ", "ha_token", "authorization", "password"):
        if needle in lowered:
            raise ValueError("refusing to persist secret-like control payload")
    return text
