"""Best-effort ntfy notifications for material battery-control transitions."""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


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
