from __future__ import annotations

import datetime as dt

import httpx
import respx

from energy_optimizer.config import Settings
from energy_optimizer.notifications import format_notification_until, send_battery_notification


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


def test_notification_until_omits_date_on_the_same_local_day() -> None:
    now = dt.datetime(2026, 8, 27, 12, 5, tzinfo=dt.UTC)
    expiry = dt.datetime(2026, 8, 27, 12, 15, tzinfo=dt.UTC)

    assert (
        format_notification_until(expiry, now=now, tz="Europe/Warsaw") == "14:15"
    )


def test_notification_until_includes_date_on_another_local_day() -> None:
    now = dt.datetime(2026, 8, 27, 21, 50, tzinfo=dt.UTC)
    expiry = dt.datetime(2026, 8, 27, 22, 15, tzinfo=dt.UTC)

    assert (
        format_notification_until(expiry, now=now, tz="Europe/Warsaw")
        == "2026-08-28 00:15"
    )
