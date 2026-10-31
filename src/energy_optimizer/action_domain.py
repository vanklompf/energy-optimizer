"""Domain model for one bounded, planner-originated battery action."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum


class ActionKind(StrEnum):
    GRID_CHARGE = "GRID_CHARGE"
    EXPORT = "EXPORT"
    PV_EXPORT = "PV_EXPORT"


class ActionStatus(StrEnum):
    QUEUED = "QUEUED"
    STARTING = "STARTING"
    ACTIVE = "ACTIVE"
    RESTORING_LOCAL = "RESTORING_LOCAL"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


TERMINAL_STATUSES = frozenset(
    {
        ActionStatus.COMPLETED,
        ActionStatus.CANCELLED,
        ActionStatus.FAILED,
        ActionStatus.ABORTED,
    }
)

IN_FLIGHT_STATUSES = frozenset(set(ActionStatus) - set(TERMINAL_STATUSES))

_TRANSITIONS = {
    ActionStatus.QUEUED: {
        ActionStatus.STARTING,
        ActionStatus.RESTORING_LOCAL,
        ActionStatus.CANCELLED,
    },
    ActionStatus.STARTING: {ActionStatus.ACTIVE, ActionStatus.RESTORING_LOCAL},
    # Direct completion transfers ownership to an adjacent remote continuation.
    ActionStatus.ACTIVE: {ActionStatus.RESTORING_LOCAL, ActionStatus.COMPLETED},
    ActionStatus.RESTORING_LOCAL: set(TERMINAL_STATUSES) | {ActionStatus.RECOVERY_REQUIRED},
    ActionStatus.RECOVERY_REQUIRED: {ActionStatus.RESTORING_LOCAL},
}


def can_transition(current: ActionStatus, target: ActionStatus) -> bool:
    return target in _TRANSITIONS.get(current, set())


@dataclass(frozen=True, slots=True)
class ActionSpec:
    interval_start: dt.datetime
    interval_end: dt.datetime
    source_run_id: str
    kind: ActionKind
    requested_power_kw: float
    target_energy_kwh: float
    cutoff_soc_pct: float
    charge_mode: str | None = None


@dataclass(frozen=True, slots=True)
class ActionSample:
    sampled_at: dt.datetime
    soc_pct: float
    power_kw: float


def integrated_energy_kwh(
    *, previous_at: dt.datetime | None, sampled_at: dt.datetime, power_kw: float
) -> float:
    if previous_at is None or sampled_at <= previous_at:
        return 0.0
    hours = (sampled_at - previous_at).total_seconds() / 3600.0
    return max(0.0, power_kw) * hours
