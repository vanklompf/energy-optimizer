from __future__ import annotations

import httpx
import respx

from energy_optimizer.config import Settings
from energy_optimizer.notifications import send_battery_notification


@respx.mock
async def test_battery_notification_posts_to_configured_topic() -> None:
    route = respx.post("https://ntfy.sh/pvopti-alerts").mock(
        return_value=httpx.Response(200)
    )

    await send_battery_notification(
        Settings(db=":memory:", mqtt_enabled=False, ntfy_topic="pvopti-alerts"),
        title="PvOpti: battery control lockout",
        message="Battery control locked out.",
        priority="high",
    )

    assert route.called
    request = route.calls[0].request
    assert request.headers["title"] == "PvOpti: battery control lockout"
    assert request.headers["priority"] == "high"
    assert request.content == b"Battery control locked out."


@respx.mock
async def test_battery_notification_is_disabled_without_topic() -> None:
    await send_battery_notification(
        Settings(db=":memory:", mqtt_enabled=False),
        title="ignored",
        message="ignored",
    )

    assert not respx.calls
