from __future__ import annotations

import datetime as dt

import httpx
import pytest
import respx
from sqlalchemy import text

from energy_optimizer.action_domain import ActionKind, ActionSpec
from energy_optimizer.action_store import create_for_interval
from energy_optimizer.config import Settings
from energy_optimizer.notifications import (
    finish_notification_period,
    format_notification_until,
    send_battery_notification,
    start_notification_period,
)
from energy_optimizer.store import (
    BatteryActionRow,
    BatteryNotificationPeriod,
    PlanStep,
    SchemaMetadata,
    Store,
)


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


def _period_store(path=":memory:"):
    store = Store(str(path))
    store.create_all()
    now = dt.datetime(2026, 8, 27, 12, tzinfo=dt.UTC)
    with store.session() as session:
        action, _ = create_for_interval(session, ActionSpec(
            interval_start=now, interval_end=now + dt.timedelta(minutes=15),
            source_run_id="plan", kind=ActionKind.EXPORT,
            requested_power_kw=3, target_energy_kwh=0.75, cutoff_soc_pct=15,
        ))
        for minutes, power in [(0, 3), (15, 3), (30, 2), (45, 2), (60, 1)]:
            session.add(PlanStep(
                run_id="plan", interval_start=now + dt.timedelta(minutes=minutes),
                dt_hours=0.25, planner_mode="EXPORT", commanded_battery_kwh=power / 4,
            ))
    return store, now, action.action_id


def test_period_schedule_groups_power_ranges_and_survives_restart(tmp_path) -> None:
    path = tmp_path / "notifications.sqlite"
    store, now, action_id = _period_store(path)
    settings = Settings(db=":memory:", mqtt_enabled=False)
    message = start_notification_period(
        store, settings, action_id=action_id, power_kw=3, now=now,
    )
    assert message == (
        "Battery export planned: 14:00–15:15\n"
        "- 14:00–14:30: 3.0 kW\n- 14:30–15:00: 2.0 kW\n- 15:00–15:15: 1.0 kW"
    )
    store.engine.dispose()
    store = Store(str(path))
    store.create_all()
    assert start_notification_period(
        store, settings, action_id=action_id, power_kw=3, now=now,
    ) is None
    with store.session() as session:
        # A replan and changed command power must not generate a new slot alert.
        next_action, _ = create_for_interval(session, ActionSpec(
            interval_start=now + dt.timedelta(minutes=15),
            interval_end=now + dt.timedelta(minutes=30), source_run_id="new-plan",
            kind=ActionKind.EXPORT, requested_power_kw=2, target_energy_kwh=0.5,
            cutoff_soc_pct=15,
        ))
    assert start_notification_period(
        store, settings, action_id=next_action.action_id, power_kw=2,
        now=now + dt.timedelta(minutes=15),
    ) is None


@pytest.mark.parametrize("stop_minutes,expected", [(47, True), (75, False), (76, False)])
def test_export_finish_only_notifies_early_once(stop_minutes, expected) -> None:
    store, now, action_id = _period_store()
    settings = Settings(db=":memory:", mqtt_enabled=False)
    start_notification_period(store, settings, action_id=action_id, power_kw=3, now=now)
    message = finish_notification_period(
        store, settings, now=now + dt.timedelta(minutes=stop_minutes),
        reason="export_soc_cutoff",
    )
    assert bool(message) is expected
    if expected:
        assert message == (
            "Battery export ended early at 14:47; planned until 15:15. "
            "Reason: export soc cutoff."
        )
    assert finish_notification_period(
        store, settings, now=now, reason="export_soc_cutoff",
    ) is None


@pytest.mark.parametrize("gap", [False, True])
def test_period_stops_at_mode_change_or_gap(gap) -> None:
    store, now, action_id = _period_store()
    with store.session() as session:
        step = session.get(PlanStep, ("plan", now + dt.timedelta(minutes=30)))
        if gap:
            session.delete(step)
        else:
            step.planner_mode = "GRID_CHARGE"
    message = start_notification_period(
        store, Settings(db=":memory:"), action_id=action_id, power_kw=3, now=now,
    )
    assert message == "Battery export planned: 14:00–14:30\n- 14:00–14:30: 3.0 kW"
    with store.session() as session:
        period = session.get(BatteryNotificationPeriod, "current")
        assert period.planned_end.replace(tzinfo=dt.UTC) == now + dt.timedelta(minutes=30)


def test_v4_migration_preserves_actions_and_adds_notification_state() -> None:
    store, now, action_id = _period_store()
    with store.session() as session:
        session.execute(text("DROP TABLE battery_notification_period"))
        session.get(SchemaMetadata, "schema").version = 4
    store.create_all()
    store.create_all()
    with store.session() as session:
        assert session.get(BatteryActionRow, action_id).kind == "EXPORT"
        assert session.get(SchemaMetadata, "schema").version == 5
    assert start_notification_period(
        store, Settings(db=":memory:"), action_id=action_id, power_kw=3, now=now,
    ) is not None
