"""Best-effort ntfy notifications for material battery-control transitions."""

from __future__ import annotations

import datetime as dt
import logging
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from .config import Settings
from .store import BatteryActionRow, BatteryNotificationPeriod, PlanStep, Store

logger = logging.getLogger(__name__)


def _aware(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value


def start_notification_period(
    store: Store,
    settings: Settings,
    *,
    action_id: str,
    power_kw: float | None,
    now: dt.datetime,
) -> str | None:
    """Persist a period and render its schedule; adjacent actions stay silent."""
    with store.session() as session:
        action = session.get(BatteryActionRow, action_id)
        if action is None:
            return None
        period = session.get(BatteryNotificationPeriod, "current")
        if period is not None and period.kind == action.kind and (
            period.action_id == action_id
            or _aware(period.interval_end) == _aware(action.interval_start)
        ):
            period.action_id = action_id
            period.interval_end = action.interval_end
            return None
        start = max(now, _aware(action.interval_start))
        end = _aware(action.interval_end)
        ranges = [(start, end, power_kw if power_kw is not None else action.requested_power_kw)]
        steps = session.scalars(
            select(PlanStep)
            .where(
                PlanStep.run_id == action.source_run_id,
                PlanStep.interval_start >= end,
            )
            .order_by(PlanStep.interval_start)
        )
        for step in steps:
            if (
                _aware(step.interval_start) != end
                or step.planner_mode != action.kind
                or step.dt_hours <= 0
            ):
                break
            power = step.commanded_battery_kwh / step.dt_hours
            if action.kind != "PV_EXPORT" and power <= settings.battery_control_deadband_kw:
                break
            end += dt.timedelta(hours=step.dt_hours)
            # Match the displayed precision when collapsing identical settings.
            if f"{ranges[-1][2]:.1f}" == f"{power:.1f}":
                ranges[-1] = (ranges[-1][0], end, ranges[-1][2])
            else:
                ranges.append((_aware(step.interval_start), end, power))
        if period is None:
            period = BatteryNotificationPeriod(key="current")
            session.add(period)
        period.kind = action.kind
        period.action_id = action_id
        period.planned_end = end
        period.interval_end = action.interval_end
        kind = ("PV surplus export" if action.kind == "PV_EXPORT" else
                "Grid import" if action.kind == "GRID_CHARGE" else "Battery export")

    def clock(value: dt.datetime) -> str:
        return format_notification_until(value, now=now, tz=settings.tz)

    if action.kind == "PV_EXPORT":
        return (
            f"PV surplus export: {clock(start)}–{clock(end)}. "
            f"Native self-consumption, charge ceiling {action.cutoff_soc_pct:.1f}%; "
            "export follows actual solar surplus, no forced battery discharge."
        )
    return "\n".join([
        f"{kind} planned: {clock(start)}–{clock(end)}",
        *(f"- {clock(begin)}–{clock(finish)}: {power:.1f} kW"
          for begin, finish, power in ranges),
    ])


def finish_notification_period(
    store: Store,
    settings: Settings,
    *,
    now: dt.datetime,
    reason: str,
) -> str | None:
    """Forget the announced period; only an early export finish needs a message."""
    with store.session() as session:
        period = session.get(BatteryNotificationPeriod, "current")
        if period is None:
            return None
        planned_end = _aware(period.planned_end)
        early_export = period.kind == "EXPORT" and now < planned_end
        session.delete(period)
    if not early_export:
        return None
    stopped = format_notification_until(now, now=now, tz=settings.tz)
    planned = format_notification_until(planned_end, now=now, tz=settings.tz)
    return (
        f"Battery export ended early at {stopped}; planned until {planned}. "
        f"Reason: {reason.replace('_', ' ')}."
    )


def format_notification_until(
    expiry: dt.datetime,
    *,
    now: dt.datetime,
    tz: str,
) -> str:
    """Render an until-time for ntfy: local clock, no seconds, time-only when same day."""
    zone = ZoneInfo(tz)
    local_expiry = _as_local(expiry, zone)
    local_now = _as_local(now, zone)
    clock = local_expiry.strftime("%H:%M")
    if local_expiry.date() == local_now.date():
        return clock
    return f"{local_expiry.strftime('%Y-%m-%d')} {clock}"


def _as_local(value: dt.datetime, zone: ZoneInfo) -> dt.datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(zone)


async def send_battery_notification(
    settings: Settings,
    *,
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "battery",
) -> None:
    """Publish without allowing notification failures to affect battery control."""
    if not settings.ntfy_topic:
        return
    headers = {"Title": title, "Priority": priority, "Tags": tags}
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    url = f"{settings.ntfy_url.rstrip('/')}/{quote(settings.ntfy_topic, safe='')}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(url, content=message.encode(), headers=headers)
            response.raise_for_status()
    except Exception:  # Notification delivery must never affect battery control.
        logger.exception("Failed to send ntfy battery notification: %s", title)
