from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from energy_optimizer.action_domain import ActionKind, ActionSpec
from energy_optimizer.action_store import create_for_interval, record_authorization, record_outcome
from energy_optimizer.control_store import (
    claim_path_loss_recovery,
    clear_lockout,
    ensure_controller_state,
    is_locked_out,
    release_lease,
    renew_lease,
    set_lockout,
    try_acquire_lease,
)
from energy_optimizer.store import BatteryActionRow, BatteryCommandEvent, Store


@pytest.fixture()
def store() -> Store:
    s = Store(":memory:")
    s.create_all()
    return s


def test_action_row_records_authorization_and_physical_outcome(store: Store) -> None:
    start = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    with store.session() as session:
        action, _ = create_for_interval(
            session,
            ActionSpec(
                interval_start=start,
                interval_end=start + dt.timedelta(minutes=15),
                source_run_id="run-1",
                kind=ActionKind.GRID_CHARGE,
                requested_power_kw=0.5,
                target_energy_kwh=0.125,
                cutoff_soc_pct=100.0,
            ),
        )
        record_authorization(
            session,
            action.action_id,
            intent={"direction": "CHARGE", "power_kw": 0.5},
            allowed=True,
            blockers=[],
        )
        record_outcome(
            session,
            action.action_id,
            phase="ENTRY",
            observed_state="ACTIVE_CHARGE",
            physical={"battery_power_kw": 0.5},
            latency_ms=120.0,
        )
        record_outcome(
            session,
            action.action_id,
            phase="RESTORE",
            observed_state="LOCAL_MSC",
            physical={"verified": True},
            reason="interval_expired",
        )
        done = session.get(BatteryActionRow, action.action_id)
        events = session.scalars(
            select(BatteryCommandEvent).order_by(BatteryCommandEvent.created_at)
        ).all()
        assert done is not None
        assert done.authorization_allowed is True
        assert done.observed_state == "LOCAL_MSC"
        assert done.error_code is None
        assert [event.phase for event in events] == ["ENTRY", "RESTORE"]
        assert events[0].observed_state == "ACTIVE_CHARGE"
        assert events[1].reason == "interval_expired"


def test_unowned_fallback_outcome_is_retained(store: Store) -> None:
    with store.session() as session:
        assert (
            record_outcome(
                session,
                None,
                phase="RESTORE",
                observed_state="LOCAL_MSC",
                physical={"verified": True},
                reason="startup_reconcile",
            )
            is None
        )

    with store.session() as session:
        event = session.scalar(select(BatteryCommandEvent))
    assert event is not None
    assert event.action_id is None
    assert event.reason == "startup_reconcile"


def test_refuses_secret_like_intent_payload(store: Store) -> None:
    start = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    with store.session() as session:
        action, _ = create_for_interval(
            session,
            ActionSpec(
                interval_start=start,
                interval_end=start + dt.timedelta(minutes=15),
                source_run_id="run-1",
                kind=ActionKind.GRID_CHARGE,
                requested_power_kw=0.5,
                target_energy_kwh=0.125,
                cutoff_soc_pct=100.0,
            ),
        )
        with pytest.raises(ValueError, match="secret"):
            record_authorization(
                session,
                action.action_id,
                intent={"ha_token": "should-not-store"},
                allowed=False,
                blockers=[],
            )


def test_lease_compare_and_swap(store: Store) -> None:
    now = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    with store.session() as session:
        assert try_acquire_lease(session, owner_id="a", ttl_seconds=30, now=now) is True
        assert try_acquire_lease(session, owner_id="b", ttl_seconds=30, now=now) is False
        assert try_acquire_lease(session, owner_id="a", ttl_seconds=30, now=now) is True
        # Expired lease can be stolen.
        later = now + dt.timedelta(seconds=31)
        assert try_acquire_lease(session, owner_id="b", ttl_seconds=30, now=later) is True
        assert release_lease(session, owner_id="a") is False
        assert release_lease(session, owner_id="b") is True


def test_lease_renewal_requires_current_unexpired_owner(store: Store) -> None:
    now = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    with store.session() as session:
        assert try_acquire_lease(session, owner_id="a", ttl_seconds=30, now=now)
        assert renew_lease(
            session,
            owner_id="a",
            ttl_seconds=60,
            now=now + dt.timedelta(seconds=20),
        )
        assert not renew_lease(
            session,
            owner_id="b",
            ttl_seconds=60,
            now=now + dt.timedelta(seconds=20),
        )
        assert not renew_lease(
            session,
            owner_id="a",
            ttl_seconds=60,
            now=now + dt.timedelta(seconds=81),
        )


def test_concurrent_lease_acquisition(store: Store) -> None:
    # SQLite StaticPool is not a multi-writer lock manager; verify CAS semantics by
    # serializing conflicting acquires under the same transactional rules.
    now = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    winners = 0
    for owner in (f"owner-{i}" for i in range(8)):
        with store.session() as session:
            if try_acquire_lease(session, owner_id=owner, ttl_seconds=60, now=now):
                winners += 1
    assert winners == 1


def test_path_loss_lockout_expires_and_recovery_is_claimed_once(store: Store) -> None:
    now = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    with store.session() as session:
        set_lockout(session, reason="fallback_ha_unreachable", duration_seconds=1, now=now)
        assert is_locked_out(session, now=now) is True
        assert is_locked_out(session, now=now + dt.timedelta(seconds=2)) is False
        # Recovery claim is still one-shot while the original reason is present.
        set_lockout(session, reason="fallback_ha_unreachable", duration_seconds=60, now=now)
        assert claim_path_loss_recovery(session, now=now) is True
        assert claim_path_loss_recovery(session, now=now) is False
        clear_lockout(session, now=now)
        assert is_locked_out(session, now=now) is False


def test_lockout_persistence(store: Store) -> None:
    now = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    with store.session() as session:
        set_lockout(session, reason="mismatch", duration_seconds=3600, now=now)
        assert is_locked_out(session, now=now) is True
        assert is_locked_out(session, now=now + dt.timedelta(seconds=3601)) is False
        clear_lockout(session, now=now)
        assert is_locked_out(session, now=now) is False


def test_clear_lockout_from_lockout_state_disarms(store: Store) -> None:
    now = dt.datetime(2026, 8, 17, 23, 32, tzinfo=dt.UTC)
    with store.session() as session:
        set_lockout(session, reason="fallback_unverified", duration_seconds=3600, now=now)
        row = clear_lockout(session, now=now)
        assert row.lockout_until is None
        assert row.state == "DISARMED"


def test_clear_lockout_preserves_live_active_charge(store: Store) -> None:
    now = dt.datetime(2026, 8, 17, 23, 32, tzinfo=dt.UTC)
    with store.session() as session:
        set_lockout(session, reason="fallback_unverified", duration_seconds=3600, now=now)
        row = ensure_controller_state(session)
        row.state = "ACTIVE_CHARGE"
        row = clear_lockout(session, now=now)
        assert row.lockout_until is None
        assert row.lockout_reason is None
        assert row.state == "ACTIVE_CHARGE"
