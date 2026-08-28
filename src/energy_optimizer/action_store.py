"""Atomic persistence operations for bounded battery actions."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import cast

from sqlalchemy import select, update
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
from .store import BatteryActionRow, utcnow


def create_for_interval(session: Session, spec: ActionSpec) -> tuple[BatteryActionRow, bool]:
    """Claim an interval once. A replan can never replace its durable action."""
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


def _aware(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)
