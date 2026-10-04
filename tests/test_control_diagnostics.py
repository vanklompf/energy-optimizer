from __future__ import annotations

import asyncio
import datetime as dt
import json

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


async def test_delayed_neutral_is_verified_before_deadline_with_source_evidence(store):
    settings = _settings()
    ha = remote_ha(settings)
    controller = _controller(ha, FakePhysical([_phys(-4), _phys(-2), _phys(0)]), settings)

    def persist(event):
        with store.session() as session:
            record_diagnostic(session, "action", event)

    controller._on_event = persist
    outcome = await controller.fallback("interval_expired", command_id="action")
    assert outcome.control.physical_verified
    assert outcome.verification["neutral_verified"] is True
    with store.session() as session:
        events = list(session.scalars(select(BatteryCommandEvent)))
    timeline = [json.loads(event.physical_json) for event in events]
    first = next(event for event in timeline if event["phase"] == "neutral_first_read")
    neutral = next(event for event in timeline if event["phase"] == "neutral_sample")
    assert first["battery_kw"] == -4
    assert neutral["battery_kw"] == 0
    assert neutral["source_at"] >= first["source_at"]
    assert neutral["age_seconds"] >= 0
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
    assert result.control.failure_reason == "fallback_neutral_timeout"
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


async def test_local_outer_timeout_keeps_counter_and_pending_read():
    class HangAfterOne(FakePhysical):
        async def read_physical(self):
            if getattr(self, "read_once", False):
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
    async def yield_poll(_seconds):
        await asyncio.sleep(0)

    controller = SigenergyController(
        ha, settings, physical=HangAfterOne([_phys(-0.289)]), sleep=yield_poll,
    )
    assert not await controller._wait_local_after_fallback(cancel_event=None)
    timeout = controller._timeline[-1]
    assert timeout["read_deadline_expired"]
    assert timeout["samples"] == 1
    assert timeout["last_sample"]["pending_read"] == "physical"
    assert timeout["last_sample"]["battery_kw"] == -0.289
    assert timeout["last_sample"]["battery_freshness"]["rejection_reason"] is None
