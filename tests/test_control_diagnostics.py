from __future__ import annotations

import asyncio
import datetime as dt
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from energy_optimizer.action_store import record_diagnostic
from energy_optimizer.ha_client import ENTITY_EMS_MODE
from energy_optimizer.service import Service
from energy_optimizer.sigenergy_control import SigenergyController
from energy_optimizer.store import BatteryCommandEvent, Store
from test_sigenergy_control import FakeHa, FakePhysical, _controller, _phys, _settings, _state


def remote_ha(settings):
    return FakeHa(states={settings.battery_control_remote_ems_switch_entity: _state(
        settings.battery_control_remote_ems_switch_entity, "on"
    )}, number_register_ack_reliable=True)


async def test_off_first_recovery_retains_full_source_evidence(store):
    settings = _settings()
    ha = remote_ha(settings)
    controller = _controller(ha, FakePhysical([_phys(-4), _phys(-2), _phys(0)]), settings)

    def persist(event):
        with store.session() as session:
            record_diagnostic(session, "action", event)

    controller._on_event = persist
    outcome = await controller.fallback("interval_expired", command_id="action")
    assert outcome.control.physical_verified
    assert outcome.verification["neutral_verified"] is None
    with store.session() as session:
        events = list(session.scalars(select(BatteryCommandEvent)))
    timeline = [json.loads(event.physical_json) for event in events]
    first = next(event for event in timeline if event["phase"] == "local_first_read")
    neutral = next(event for event in timeline if event["phase"] == "local_power_verified")
    assert first["battery_kw"] == -4
    assert neutral["battery_kw"] == 0
    assert neutral["source_at"] >= first["source_at"]
    assert neutral["age_seconds"] >= 0
    assert {"grid_export_kw", "load_kw", "pv_kw", "soc_pct", "command_mode", "source_times"} <= (
        first.keys()
    )
    assert [event["sequence"] for event in timeline] == list(range(len(timeline)))


async def test_same_fresh_report_is_not_three_independent_local_samples():
    class FrozenAfterFirst(FakePhysical):
        async def read_physical(self):
            if not self.freeze_timestamps:
                self.sequence = [_phys(0, updated_at=dt.datetime.now(dt.UTC))]
                self.freeze_timestamps = True
            return await super().read_physical()

    settings = _settings()
    ha = FakeHa(states={
        settings.battery_control_remote_ems_switch_entity: _state(
            settings.battery_control_remote_ems_switch_entity, "off"
        ), ENTITY_EMS_MODE: _state(ENTITY_EMS_MODE, "Maximum Self Consumption"),
    })
    controller = _controller(ha, FrozenAfterFirst([_phys(0)]), settings)
    assert not await controller._wait_local_after_fallback(cancel_event=None)
    assert controller._timeline[-1]["samples"] == 1
    observations = [e for e in controller._timeline if e["phase"] == "local_observation"]
    assert len(observations) == 1
    assert observations[0]["qualifying"] is True
    assert observations[0]["sample_counted"] is True
    assert observations[0]["samples_before"] == 0
    assert observations[0]["samples"] == 1
    assert not any(e["phase"] == "local_streak_reset" for e in controller._timeline)
    assert controller._timeline[-1]["last_sample"]["sample_counted"] is False


async def test_physical_read_exception_still_attempts_off():
    class BrokenPhysical(FakePhysical):
        async def read_physical(self):
            raise ConnectionError("read failed")

    settings = _settings()
    ha = remote_ha(settings)
    result = await _controller(ha, BrokenPhysical([_phys(0)]), settings).fallback("test")
    assert not result.control.physical_verified
    assert ha.states[settings.battery_control_remote_ems_switch_entity].state == "off"
    assert result.control.failure_reason == "restore_exception:ConnectionError"


async def test_blocked_read_is_bounded_and_cleanup_runs():
    class BlockedPhysical(FakePhysical):
        async def read_physical(self):
            await asyncio.Event().wait()

    settings = _settings().model_copy(update={
        "battery_control_physical_verify_timeout_seconds": 0.01,
    })
    ha = remote_ha(settings)
    controller = SigenergyController(ha, settings, physical=BlockedPhysical([_phys(0)]))
    result = await asyncio.wait_for(controller.fallback("test"), timeout=1)
    assert result.control.failure_reason == "fallback_local_behavior_unverified"
    assert not result.control.physical_verified
    assert ha.states[controller.remote_switch].state == "off"


async def test_failing_diagnostic_sink_does_not_change_cleanup():
    settings = _settings()
    ha = remote_ha(settings)
    controller = _controller(ha, FakePhysical([_phys(0)]), settings)

    def broken_sink(event):
        raise OSError("diagnostic sink unavailable")

    controller._on_event = broken_sink
    result = await controller.fallback("test")
    assert result.control.physical_verified
    assert ha.states[controller.remote_switch].state == "off"


async def test_database_writer_contention_does_not_delay_off(tmp_path):
    import sqlite3
    import time

    path = str(tmp_path / "locked.sqlite")
    store = Store(path)
    store.create_all()
    settings = _settings()
    service = Service(settings, store)
    ha = remote_ha(settings)
    controller = _controller(ha, FakePhysical([_phys(0)]), settings)
    controller._on_event = lambda event: service._control_diagnostic("action", event)
    writer = sqlite3.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        result = await controller.fallback("test")
        assert time.monotonic() - started < 1
        assert result.control.physical_verified
        assert ha.states[controller.remote_switch].state == "off"
    finally:
        writer.rollback()
        writer.close()


@pytest.mark.parametrize("remote,mode,reason", [
    ("on", "Maximum Self Consumption", "remote_ems_not_off"),
    ("unavailable", "Maximum Self Consumption", "remote_ems_not_off"),
    ("off", "Standby", "work_mode_not_msc"),
])
async def test_local_timeout_preserves_rejected_predicate(remote, mode, reason):
    settings = _settings()
    ha = FakeHa(states={
        settings.battery_control_remote_ems_switch_entity: _state(
            settings.battery_control_remote_ems_switch_entity, remote,
        ), ENTITY_EMS_MODE: _state(ENTITY_EMS_MODE, mode),
    })
    controller = _controller(ha, FakePhysical([_phys(-0.289)]), settings)
    assert not await controller._wait_local_after_fallback(cancel_event=None)
    evidence = controller._timeline[-1]["last_sample"]
    assert evidence["remote_ems"] == remote
    assert evidence["rejection_reason"] == reason
    assert evidence["samples"] == 0
    assert evidence["required_samples"] == 3


@pytest.mark.parametrize("phase", ["remote_ems", "physical", "work_mode"])
async def test_local_outer_timeout_keeps_counter_and_pending_read(phase):
    class HangAfterOne(FakePhysical):
        async def read_physical(self):
            if phase == "physical" and getattr(self, "read_once", False):
                await asyncio.Event().wait()
            self.read_once = True
            return await super().read_physical()

    settings = _settings().model_copy(update={
        "battery_control_physical_verify_timeout_seconds": 0.02,
    })
    ha = FakeHa(states={
        settings.battery_control_remote_ems_switch_entity: _state(
            settings.battery_control_remote_ems_switch_entity, "off",
        ), ENTITY_EMS_MODE: _state(ENTITY_EMS_MODE, "Maximum Self Consumption"),
    })
    polls = [0]

    async def read_state(entity):
        if entity == settings.battery_control_remote_ems_switch_entity:
            polls[0] += 1
            if phase == "remote_ems" and polls[0] > 1:
                await asyncio.Event().wait()
        elif phase == "work_mode" and polls[0] > 1:
            await asyncio.Event().wait()
        return ha.states.get(entity)

    ha.get_state = read_state
    async def yield_poll(_seconds):
        await asyncio.sleep(0)

    controller = SigenergyController(
        ha, settings, physical=HangAfterOne([_phys(-0.289)]), sleep=yield_poll,
    )
    assert not await controller._wait_local_after_fallback(cancel_event=None)
    timeout = controller._timeline[-1]
    assert timeout["read_deadline_expired"]
    assert timeout["samples"] == 1
    assert timeout["last_sample"]["pending_read"] == phase
    assert timeout["last_sample"]["battery_kw"] == -0.289
    assert timeout["last_sample"]["battery_freshness"]["rejection_reason"] is None
    assert timeout["last_sample"]["deadline_remaining_seconds"] == 0
    completed = {"remote_ems": set(), "physical": {"remote_ems"},
                 "work_mode": {"remote_ems", "physical"}}
    assert set(timeout["last_sample"]["read_durations_ms"]) == completed[phase]
    assert timeout["last_sample"]["samples_before"] == 1


def local_ha(settings):
    return FakeHa(states={
        settings.battery_control_remote_ems_switch_entity: _state(
            settings.battery_control_remote_ems_switch_entity, "off",
        ), ENTITY_EMS_MODE: _state(ENTITY_EMS_MODE, "Maximum Self Consumption"),
    })


@pytest.fixture
def wall_clock(monkeypatch):
    clock = [dt.datetime(2026, 10, 14, 12, tzinfo=dt.UTC)]

    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr("energy_optimizer.sigenergy_control.dt.datetime", FixedDateTime)
    return clock


async def test_local_observations_persist_streak_reset_and_recovery(store):
    settings = _settings()
    controller = _controller(local_ha(settings), FakePhysical([
        _phys(-0.3), _phys(-0.3), _phys(0.4, grid_in=0.6),
        _phys(-0.3), _phys(-0.3), _phys(-0.3),
    ]), settings)

    def persist(event):
        with store.session() as session:
            record_diagnostic(session, "action", event)

    controller._on_event = persist
    assert await controller._wait_local_after_fallback(cancel_event=None)
    with store.session() as session:
        events = list(session.scalars(select(BatteryCommandEvent).order_by(
            BatteryCommandEvent.created_at,
        )))
    timeline = [json.loads(event.physical_json) for event in events]
    observations = [e for e in timeline if e["phase"] == "local_observation"]
    assert [(e["samples_before"], e["samples"]) for e in observations] == [
        (0, 1), (1, 2), (2, 0), (0, 1), (1, 2), (2, 3),
    ]
    reset = next(e for e in timeline if e["phase"] == "local_streak_reset")
    assert reset["rejection_reasons"] == ["charging_with_grid_import"]
    assert reset["streak_reset"] is True
    assert reset["qualifying"] is False
    for observation in observations:
        assert set(observation["read_durations_ms"]) == {"remote_ems", "physical", "work_mode"}
        assert all(value >= 0 for value in observation["read_durations_ms"].values())
        assert 0 <= observation["deadline_remaining_seconds"] <= 15
    assert timeline[-1]["phase"] == "local_power_verified"
    assert timeline[-1]["samples"] == 3
    assert timeline[-1]["diagnostic_events_emitted"] == 7
    assert timeline[-1]["diagnostic_events_suppressed"] == 0
    assert timeline[-1]["streak_resets"] == 1
    assert timeline[-1]["rejection_reason"] is None


@pytest.mark.parametrize("fault,reason", [
    ("remote", "remote_ems_not_off"),
    ("mode", "work_mode_not_msc"),
    ("grid", "grid:source_pre_request"),
    ("grid_stale", "grid:source_stale"),
    ("battery", "battery:power_missing_or_nonfinite"),
])
async def test_local_reset_records_exact_rejection_and_preserves_three_samples(
    fault, reason, wall_clock,
):
    settings = _settings(battery_control_max_telemetry_age_seconds=1)
    ha = local_ha(settings)
    poll = [0]

    async def state(entity):
        if entity == settings.battery_control_remote_ems_switch_entity:
            poll[0] += 1
            wall_clock[0] += dt.timedelta(seconds=1)
            if fault == "remote" and poll[0] == 3:
                return _state(entity, "on")
        elif fault == "mode" and poll[0] == 3:
            return _state(entity, "Standby")
        return ha.states.get(entity)

    ha.get_state = state

    class FaultyPhysical(FakePhysical):
        async def read_physical(self):
            sample = await super().read_physical()
            if poll[0] == 3:
                if fault == "grid":
                    sample = replace(sample, grid_import_updated_at=dt.datetime.now(dt.UTC)
                                     - dt.timedelta(minutes=1))
                if fault == "battery":
                    sample = replace(sample, battery_power_kw=None)
                if fault == "grid_stale":
                    sample = replace(sample, grid_import_updated_at=wall_clock[0]
                                     - dt.timedelta(seconds=2))
            return sample

    controller = _controller(ha, FaultyPhysical([_phys(-0.3)]), settings)
    assert await controller._wait_local_after_fallback(cancel_event=None)
    reset = next(e for e in controller._timeline if e["phase"] == "local_streak_reset")
    assert reset["rejection_reasons"] == [reason]
    assert (reset["samples_before"], reset["samples"]) == (2, 0)
    assert controller._timeline[-1]["samples"] == 3
    assert poll[0] == 6
    if fault == "remote":
        assert reset["power_observed_this_iteration"] is False
        assert reset["battery_kw"] is None
        assert reset["grid_source_at"] is None
        assert set(reset["read_durations_ms"]) == {"remote_ems"}


async def test_cached_local_report_emits_only_predicate_change_and_reset(wall_clock):
    settings = _settings(battery_control_max_telemetry_age_seconds=1)
    ha = local_ha(settings)

    async def state(entity):
        if entity == settings.battery_control_remote_ems_switch_entity:
            wall_clock[0] += dt.timedelta(seconds=1)
        return ha.states.get(entity)

    ha.get_state = state

    class CachedPhysical(FakePhysical):
        async def read_physical(self):
            if not self.freeze_timestamps:
                self.sequence = [_phys(-0.3, updated_at=wall_clock[0])]
                self.freeze_timestamps = True
            return await super().read_physical()

    controller = _controller(ha, CachedPhysical([_phys(-0.3)]), settings)
    assert not await controller._wait_local_after_fallback(cancel_event=None)
    observations = [e for e in controller._timeline if e["phase"] == "local_observation"]
    assert len(observations) == 2
    assert observations[0]["source_at"] == observations[1]["source_at"]
    assert observations[0]["qualifying"] is True
    assert observations[1]["rejection_reasons"] == ["battery:source_stale", "grid:source_stale"]
    reset = next(e for e in controller._timeline if e["phase"] == "local_streak_reset")
    assert (reset["samples_before"], reset["samples"]) == (1, 0)


@pytest.mark.parametrize("success", [False, True])
async def test_local_diagnostic_cap_retains_final_snapshot(monkeypatch, success):
    monkeypatch.setattr("energy_optimizer.sigenergy_control._LOCAL_VERIFICATION_EVENT_LIMIT", 2)
    settings = _settings()
    sequence = ([_phys(-0.3), _phys(-0.3), _phys(0.4, grid_in=0.6),
                 _phys(-0.3), _phys(-0.3), _phys(-0.3)]
                if success else [_phys(0.4, grid_in=0.6)])
    controller = _controller(local_ha(settings), FakePhysical(sequence), settings)
    assert await controller._wait_local_after_fallback(cancel_event=None) is success
    observations = [e for e in controller._timeline if e["phase"] == "local_observation"]
    assert len(observations) == 2
    final = controller._timeline[-1]
    assert final["phase"] == ("local_power_verified" if success else "local_power_timeout")
    sample = final if success else final["last_sample"]
    assert sample["diagnostic_events_emitted"] == 2
    assert sample["diagnostic_events_suppressed"] > 0
    assert sample["rejection_reasons"] == ([] if success else ["charging_with_grid_import"])
    assert sample["streak_resets"] == (1 if success else 0)
    assert sample["source_at"] > observations[-1]["source_at"]
    if not success:
        assert sample["deadline_remaining_seconds"] == 0
