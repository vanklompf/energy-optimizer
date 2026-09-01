"""Best-effort ntfy notifications for material battery-control transitions."""

from __future__ import annotations

import datetime as dt
import logging
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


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
