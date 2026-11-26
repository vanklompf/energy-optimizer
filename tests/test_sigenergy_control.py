from __future__ import annotations

import asyncio
import datetime as dt
import math
from dataclasses import dataclass, field, replace

import pytest

from energy_optimizer.battery_control import (
    BatteryControlIntent,
    ControlDirection,
    ControllerState,
)
from energy_optimizer.config import Settings
from energy_optimizer.ha_client import (
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_PV_POWER,
    AckResult,
    AckStatus,
    HaState,
)
from energy_optimizer.sigenergy_control import PhysicalSnapshot, SigenergyController


@dataclass
class FakeHa:
    states: dict[str, HaState] = field(default_factory=dict)
    number_register_ack_reliable: bool = False
    calls: list[tuple[str, str, dict]] = field(default_factory=list)
    select_ack: AckStatus = AckStatus.ACKNOWLEDGED
    switch_ack: AckStatus = AckStatus.ACKNOWLEDGED
    number_ack: AckStatus = AckStatus.UNACKNOWLEDGED
    honour_cancel: bool = False

    @staticmethod
    def _cancelled(
        entity_id: str,
        requested: str | float | bool,
        kwargs: dict,
        honour_cancel: bool,
    ) -> AckResult | None:
        cancel_event = kwargs.get("cancel_event")
        if honour_cancel and cancel_event is not None and cancel_event.is_set():
            return AckResult(AckStatus.CANCELLED, entity_id, requested, None, "cancelled")
        return None

    async def get_state(self, entity_id: str) -> HaState | None:
        return self.states.get(entity_id)

    async def get_states(self, entity_ids: list[str]) -> dict[str, HaState | None]:
        return {eid: self.states.get(eid) for eid in entity_ids}

    async def call_service(self, domain: str, service: str, data: dict) -> None:
        self.calls.append((domain, service, data))
        entity_id = data.get("entity_id")
        if domain == "switch" and entity_id:
            desired = "on" if service == "turn_on" else "off"
            self.states[entity_id] = _state(entity_id, desired)
            if service == "turn_off":
                self.states[ENTITY_EMS_MODE] = _state(
                    ENTITY_EMS_MODE, "Maximum Self Consumption"
                )
        if domain == "select" and entity_id:
            self.states[entity_id] = _state(
                entity_id,
                data["option"],
                attributes=self.states.get(entity_id, _state(entity_id, "")).attributes,
            )
        if domain == "number" and entity_id:
            # Simulate the contract defect: state stays at fallback 0.0 unless reliable.
            shown = str(data["value"]) if self.number_register_ack_reliable else "0.0"
            self.states[entity_id] = _state(entity_id, shown)

    async def select_option(self, entity_id: str, option: str, **kwargs) -> AckResult:
        cancelled = self._cancelled(entity_id, option, kwargs, self.honour_cancel)
        if cancelled is not None:
            return cancelled
        self.calls.append(("select", "select_option", {"entity_id": entity_id, "option": option}))
        observed = None
        if self.select_ack in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
            prev = self.states.get(entity_id)
            attrs = prev.attributes if prev else {"options": [option]}
            self.states[entity_id] = _state(entity_id, option, attributes=attrs)
            observed = option
        return AckResult(self.select_ack, entity_id, option, observed)

    async def turn_switch(self, entity_id: str, on: bool, **kwargs) -> AckResult:
        service = "turn_on" if on else "turn_off"
        self.calls.append(("switch", service, {"entity_id": entity_id}))
        desired = "on" if on else "off"
        observed = None
        if self.switch_ack in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
            self.states[entity_id] = _state(entity_id, desired)
            observed = desired
            if not on:
                self.states[ENTITY_EMS_MODE] = _state(
                    ENTITY_EMS_MODE, "Maximum Self Consumption"
                )
        return AckResult(self.switch_ack, entity_id, desired, observed)

    async def set_number(self, entity_id: str, value: float, **kwargs) -> AckResult:
        self.calls.append(("number", "set_value", {"entity_id": entity_id, "value": value}))
        if not self.number_register_ack_reliable:
            return AckResult(
                AckStatus.UNACKNOWLEDGED, entity_id, value, 0.0, "UNACKNOWLEDGED_LIMIT"
            )
        self.states[entity_id] = _state(entity_id, str(value))
        return AckResult(self.number_ack, entity_id, value, value)


@dataclass
class FakePhysical:
    sequence: list[PhysicalSnapshot]
    idx: int = 0
    freeze_timestamps: bool = False

    async def read_physical(self) -> PhysicalSnapshot:
        if self.idx < len(self.sequence) - 1:
            snap = self.sequence[self.idx]
            self.idx += 1
        else:
            snap = self.sequence[-1]
        if self.freeze_timestamps:
            return snap
        now = dt.datetime.now(tz=dt.UTC)
        return PhysicalSnapshot(
            battery_power_kw=snap.battery_power_kw,
            load_power_kw=snap.load_power_kw,
            grid_import_kw=snap.grid_import_kw,
            grid_export_kw=snap.grid_export_kw,
            soc_pct=snap.soc_pct,
            ems_mode=snap.ems_mode,
            pv_power_kw=snap.pv_power_kw,
            load_power_updated_at=now,
            pv_power_updated_at=now,
            sampled_at=now,
            battery_power_updated_at=now,
            grid_import_updated_at=now,
            grid_export_updated_at=now,
            soc_updated_at=now,
            charge_limit_kw=snap.charge_limit_kw,
            discharge_limit_kw=snap.discharge_limit_kw,
            charge_cutoff_pct=snap.charge_cutoff_pct,
            discharge_cutoff_pct=snap.discharge_cutoff_pct,
        )


def _state(entity_id: str, state: str, attributes: dict | None = None) -> HaState:
    return HaState(
        entity_id=entity_id,
        state=state,
        last_updated=dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC),
        attributes=attributes or {},
    )


def _phys(
    battery: float | None,
    *,
    grid_in: float | None = 0.0,
    grid_out: float | None = 0.0,
    soc: float | None = 50.0,
    ems_mode: str | None = None,
    updated_at: dt.datetime | None = None,
    charge_limit_kw: float | None = None,
    discharge_limit_kw: float | None = None,
    pv_kw: float | None = 0.0,
    load_kw: float | None = 0.0,
) -> PhysicalSnapshot:
    ts = updated_at or dt.datetime.now(tz=dt.UTC)
    return PhysicalSnapshot(
        battery_power_kw=battery,
        load_power_kw=load_kw,
        grid_import_kw=grid_in,
        grid_export_kw=grid_out,
        soc_pct=soc,
        ems_mode=ems_mode,
        pv_power_kw=pv_kw,
        load_power_updated_at=ts,
        pv_power_updated_at=ts,
        sampled_at=ts,
        battery_power_updated_at=ts,
        grid_import_updated_at=ts,
        grid_export_updated_at=ts,
        soc_updated_at=ts,
        charge_limit_kw=charge_limit_kw,
        discharge_limit_kw=discharge_limit_kw,
    )


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "db": ":memory:",
        # Unit fixtures represent a verified dark location at the test wall clock.
        "pv_lat": 0.0,
        "pv_lon": ((-dt.datetime.now(dt.UTC).hour * 15 + 180) % 360) - 180,
        "battery_capacity_kwh": 18.08,
        "battery_max_charge_kw": 8.8,
        "battery_max_discharge_kw": 9.6,
        "site_import_limit_kw": 11.0,
        "site_export_limit_kw": 6.6,
        "inverter_limit_kw": 6.0,
        "battery_control_grid_charge_enabled": True,
        "battery_control_physical_verify_timeout_seconds": 15.0,
        "battery_control_standby_neutral_band_kw": 0.12,
        "battery_control_command_timeout_seconds": 1.0,
        "battery_control_command_poll_seconds": 0.01,
        "battery_control_retry_limit": 1,
        "battery_control_local_charge_limit_kw": 8.8,
        "battery_control_local_discharge_limit_kw": 9.6,
        "battery_control_local_charge_cutoff_pct": 100.0,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _intent(
    *,
    direction=ControlDirection.CHARGE,
    power=0.5,
    grid_charge=True,
    export=False,
    cutoff=98.0,
):
    now = dt.datetime(2026, 8, 8, 12, 0, tzinfo=dt.UTC)
    if export:
        expected_direction: str | None = "export"
    elif grid_charge:
        expected_direction = "import"
    else:
        expected_direction = None
    return BatteryControlIntent(
        source_run_id=1,
        interval_start=now,
        direction=direction,
        requested_power_kw=power,
        cutoff_soc_pct=cutoff,
        expiry=now + dt.timedelta(minutes=15),
        grid_charge=grid_charge,
        export=export,
        expected_grid_direction=expected_direction,
        expected_grid_kw_min=0.0,
        expected_grid_kw_max=2.0,
        expected_financial_value_pln=0.1,
        reason_codes=("grid_charge_arbitrage",),
        charge_mode="Command Charging (Grid First)" if grid_charge else None,
    )


@pytest.mark.asyncio
async def test_unverified_pv_first_cannot_issue_any_entry_write():
    s = _settings(battery_control_charge_strategy="pv_first")
    ha = _armed_ha(s)
    controller = _controller(ha, FakePhysical([_phys(0.0)]), s)
    result = await controller.apply_intent(_intent())
    assert result.control.failure_reason == "pv_first_unverified"
    assert ha.calls == []


@pytest.mark.asyncio
async def test_verified_pv_first_selects_exact_persisted_mode():
    s = _settings(battery_control_charge_strategy="pv_first",
                  battery_control_pv_first_verified=True,
                  battery_control_pv_first_night_verified=True)
    ha = _armed_ha(s)
    physical = FakePhysical([_phys(0), _phys(0), _phys(0),
                             _phys(0.5, grid_in=0.7, ems_mode="Command Charging (PV First)")])
    controller = _controller(ha, physical, s)
    result = await controller.apply_intent(
        replace(_intent(), charge_mode="Command Charging (PV First)")
    )
    assert ("select", "select_option", {"entity_id": s.battery_control_mode_select_entity,
                                       "option": "Command Charging (PV First)"}) in ha.calls
    assert not any(c[2].get("option") == "Command Charging (Grid First)" for c in ha.calls)
    assert result.control.physical_verified


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [None, "Command Charging (Grid First)", "Unknown"])
async def test_charge_metadata_mismatch_cannot_enable_remote(selected):
    s = _settings(battery_control_charge_strategy="pv_first",
                  battery_control_pv_first_verified=True,
                  battery_control_pv_first_night_verified=True)
    ha = _armed_ha(s)
    controller = _controller(ha, FakePhysical([_phys(0)]), s)
    result = await controller.apply_intent(replace(_intent(), charge_mode=selected))
    assert result.control.failure_reason == "charge_strategy_missing_or_changed"
    assert ha.calls == []


@pytest.mark.asyncio
async def test_charge_region_rechecked_after_live_power_clamp(monkeypatch):
    s = _settings(battery_control_charge_strategy="pv_first",
                  battery_control_pv_first_verified=True,
                  battery_control_pv_first_night_verified=True, site_import_limit_kw=11)
    ha = _armed_ha(s)
    c = _controller(ha, FakePhysical([_phys(0, load_kw=10, pv_kw=3)]), s)
    failures = []
    async def fallback(command_id, reason, *args):
        failures.append(reason)
    monkeypatch.setattr(c, "_failure_fallback", fallback)
    await c._command_charge(replace(_intent(power=8), charge_mode="Command Charging (PV First)"),
                            "test", 0, cancel_event=None)
    assert failures == ["pv_first_outside_verified_region"]
    assert ha.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("pv_kw", [0, 1, 3])
async def test_final_charge_write_keeps_normal_limit_with_pv(monkeypatch, pv_kw):
    expected = 6.261
    s = _settings(battery_control_charge_strategy="pv_first",
                  battery_control_pv_first_verified=True,
                  battery_control_pv_first_night_verified=True,
                  inverter_limit_kw=6.6)
    ha = _armed_ha(s)
    c = _controller(ha, FakePhysical([_phys(0, load_kw=0.3, pv_kw=pv_kw)]), s)

    async def verify(*args, **kwargs):
        assert kwargs["commanded_charge_limit_kw"] == pytest.approx(expected)
        return True, None

    monkeypatch.setattr(c, "_verify_charge_command", verify)
    result = await c._command_charge(
        replace(_intent(power=8), charge_mode="Command Charging (PV First)"),
        "test", 0, cancel_event=None,
    )
    assert result.control.commanded_power_kw == pytest.approx(expected)
    assert any(call[2].get("entity_id") == s.battery_control_charge_limit_entity
               and call[2].get("value") == pytest.approx(expected) for call in ha.calls)


@pytest.mark.parametrize("pv,grid,expected", [
    (1, 6, "charge_source_inconsistent"), (3.12, 0, "solar_now_sufficient"),
])
def test_initial_pv_first_verification_checks_source_balance(pv, grid, expected):
    s = _settings(battery_control_charge_strategy="pv_first",
                  battery_control_pv_first_verified=True)
    c = _controller(_armed_ha(s), FakePhysical([]), s)
    now = dt.datetime.now(dt.UTC)
    mode = "Command Charging (PV First)"
    physical = _phys(2, load_kw=1, pv_kw=pv, grid_in=grid, ems_mode=mode)
    reason = c._reject_charge_sample(
        physical, replace(_intent(power=2), charge_mode=mode, expected_grid_kw_max=11),
        min_kw=0.5, commanded_mode=mode, commanded_charge_limit_kw=2,
        command_started_at=now-dt.timedelta(seconds=1),
    )
    assert reason == expected


def _discharge_intent(*, power=1.0, export=False, cutoff=15.0):
    return _intent(
        direction=ControlDirection.DISCHARGE,
        power=power,
        grid_charge=False,
        export=export,
        cutoff=cutoff,
    )


def _discharge_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "battery_control_enabled": True,
    }
    base.update(overrides)
    return _settings(**base)


def _armed_ha(settings: Settings, *, remote: str = "off") -> FakeHa:
    return FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, remote
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity,
                "Standby",
                attributes={
                    "options": [
                        "Standby",
                        "Command Charging (Grid First)",
                        "Command Discharging (PV First)",
                        "Command Discharging (ESS First)",
                    ]
                },
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )


def _stepping_controller(
    ha: FakeHa, physical: FakePhysical, settings: Settings, *, step: float = 0.3
) -> SigenergyController:
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += step
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    return SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )


def _controller(ha: FakeHa, physical: FakePhysical, settings: Settings | None = None):
    async def _sleep(_s: float) -> None:
        return None

    ticks = {"n": 0.0}

    def monotonic() -> float:
        ticks["n"] += 1.0
        return ticks["n"]

    return SigenergyController(
        ha,  # type: ignore[arg-type]
        settings or _settings(),
        physical=physical,
        sleep=_sleep,
        monotonic=monotonic,
    )


@pytest.mark.asyncio
async def test_unacknowledged_number_readback_does_not_block_remote_enable() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity,
                "Standby",
                attributes={"options": ["Standby", "Command Charging (Grid First)"]},
            ),
        },
        number_register_ack_reliable=False,
    )
    physical = FakePhysical([_phys(-0.05)])
    controller = _controller(ha, physical, settings)
    result = await controller.apply_intent(_intent())
    assert result.control.failure_reason != "UNACKNOWLEDGED_LIMIT"
    assert any(call[0] == "number" for call in result.service_calls)


@pytest.mark.asyncio
async def test_export_blocked_when_battery_control_disabled() -> None:
    settings = _settings(battery_control_enabled=False)
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            )
        }
    )
    physical = FakePhysical([_phys(0.0)])
    controller = _controller(ha, physical, settings)
    result = await controller.apply_intent(
        _intent(direction=ControlDirection.DISCHARGE, grid_charge=False, export=True)
    )
    assert result.control.failure_reason == "battery_control_disabled"
    assert result.service_calls == []


@pytest.mark.asyncio
async def test_non_export_discharge_is_not_a_supported_remote_action() -> None:
    settings = _discharge_settings()
    ha = _armed_ha(settings)
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby"),
            _phys(-0.05, ems_mode="Standby"),
            _phys(
                -1.0,
                grid_out=0.5,
                soc=50.0,
                ems_mode="Command Discharging (PV First)",
                discharge_limit_kw=1.0,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)
    result = await controller.apply_intent(_discharge_intent(power=1.0))

    assert result.control.failure_reason == "non_export_discharge_unsupported"
    assert result.service_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cutoff", [0.0, 5.0, 15.0, 30.0])
async def test_export_uses_ess_first_mode_and_requires_physical_export(cutoff: float) -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings)
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby"),
            _phys(-0.05, ems_mode="Standby"),
            _phys(
                -2.0,
                grid_out=1.5,
                soc=60.0,
                ems_mode="Command Discharging (ESS First)",
                discharge_limit_kw=2.0,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)
    result = await controller.apply_intent(
        _discharge_intent(power=2.0, export=True, cutoff=cutoff)
    )

    assert result.control.failure_reason is None
    assert result.control.physical_verified is True
    assert result.control.observed_state is ControllerState.ACTIVE_DISCHARGE
    options = [
        data["option"] for domain, _, data in result.service_calls if domain == "select"
    ]
    assert options[-1] == "Command Discharging (ESS First)"
    assert (
        "number", "set_value",
        {"entity_id": settings.battery_control_discharge_cutoff_entity, "value": cutoff},
    ) in result.service_calls


async def test_off_first_does_not_wait_through_anomalous_neutral_trajectory() -> None:
    settings = _settings()
    ha = FakeHa(number_register_ack_reliable=True)
    ha.states[settings.battery_control_remote_ems_switch_entity] = _state(
        settings.battery_control_remote_ems_switch_entity, "on"
    )
    physical = FakePhysical([
        # Local discharge need not be neutral after OFF. These values echo R12,
        # not a claim that its missing meter/load evidence has been recovered.
        _phys(-4.795, load_kw=4.795), _phys(-6.930, load_kw=6.930),
        _phys(-6.979, load_kw=6.979),
        _phys(-0.3, load_kw=0.3), _phys(-0.3, load_kw=0.3), _phys(-0.3, load_kw=0.3),
    ])
    original_read = physical.read_physical

    async def read_after_off():
        assert ha.states[settings.battery_control_remote_ems_switch_entity].state == "off"
        return await original_read()

    physical.read_physical = read_after_off
    controller = _controller(ha, physical, settings)
    first = await controller.fallback("interval_expired")
    assert first.control.physical_verified
    assert first.verification["neutral_verified"] is None
    assert not any(e["phase"].startswith("neutral_") for e in first.verification["timeline"])
    assert ha.calls[0][:2] == ("switch", "turn_off")
    assert ha.states[controller.remote_switch].state == "off"
    assert len([c for c in ha.calls if c[0] == "number"]) == 4
    physical.sequence = [_phys(-0.3)]
    second = await controller.fallback("automatic_recovery")
    assert second.control.physical_verified
    assert first.verification["attempt_id"] != second.verification["attempt_id"]
    assert second.verification["verification_method"] == "fresh_local_power"


@pytest.mark.parametrize("freeze", [True, False])
async def test_neutral_requires_post_request_source_report(freeze: bool) -> None:
    physical = FakePhysical([_phys(0.0)], freeze_timestamps=freeze)
    controller = _controller(FakeHa(), physical, _settings())
    assert await controller._wait_neutral(cancel_event=None) is (not freeze)


async def test_configuration_only_recovery_is_not_physically_verified() -> None:
    settings = _settings()
    ha = FakeHa()
    controller = _controller(ha, FakePhysical([_phys(0.0)], freeze_timestamps=True), settings)
    ha.states[controller.remote_switch] = _state(controller.remote_switch, "off")
    ha.states[ENTITY_EMS_MODE] = _state(ENTITY_EMS_MODE, "Maximum Self Consumption")
    for entity, value in controller._local_restore_pairs():
        ha.states[entity] = _state(entity, str(value))
    outcome = await controller.fallback("recovery")
    assert not outcome.control.physical_verified
    assert outcome.control.failure_reason == "fallback_local_behavior_unverified"


async def test_off_readback_failure_cannot_allow_restore_writes_then_recovers():
    settings = _settings()
    ha = _armed_ha(settings, remote="on")
    ha.switch_ack = AckStatus.UNAVAILABLE
    controller = _controller(ha, FakePhysical([_phys(-0.3, load_kw=0.3)]), settings)
    failed = await controller.fallback("test")
    assert not failed.control.physical_verified
    assert all(c[:2] == ("switch", "turn_off") for c in ha.calls)
    ha.switch_ack = AckStatus.ACKNOWLEDGED
    recovered = await controller.fallback("automatic_recovery")
    assert recovered.control.physical_verified
    assert recovered.verification["restore_sequence"] == "off_first"
    assert len([c for c in ha.calls if c[0] == "number"]) == 4


async def test_hanging_off_read_cannot_suppress_bounded_emergency_off(monkeypatch):
    settings = _settings(battery_control_command_timeout_seconds=0.01)
    ha = _armed_ha(settings, remote="on")

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(ha, "turn_switch", hang)
    result = await asyncio.wait_for(
        _controller(ha, FakePhysical([_phys(0)]), settings).fallback("test"), 1,
    )
    assert not result.control.physical_verified
    assert ha.calls == [("switch", "turn_off", {
        "entity_id": settings.battery_control_remote_ems_switch_entity,
    })]


@pytest.mark.parametrize("method", [
    "get_states", "get_state", "select_option", "set_number", "turn_switch",
])
async def test_restore_exception_always_attempts_off(monkeypatch, method: str) -> None:
    ha = FakeHa()
    settings = _settings()
    ha.states[settings.battery_control_remote_ems_switch_entity] = _state(
        settings.battery_control_remote_ems_switch_entity, "on"
    )

    async def fail(*args, **kwargs):
        raise ConnectionError("transport failed")

    monkeypatch.setattr(ha, method, fail)
    result = await _controller(ha, FakePhysical([_phys(0.0)]), settings).fallback("test")
    assert not result.control.physical_verified
    assert result.control.failure_reason == "restore_exception:ConnectionError"
    assert ("switch", "turn_off") in [(c[0], c[1]) for c in ha.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("margin,hard_cap,expected_ac", [(0, 6.6, 6.0), (3, 6.0, 5.82)])
async def test_export_discharge_limit_is_clamped_to_meter_headroom(
    margin, hard_cap, expected_ac,
) -> None:
    settings = _discharge_settings(battery_export_enabled=True,
                                   site_export_limit_kw=hard_cap,
                                   export_operating_margin_pct=margin)
    ha = _armed_ha(settings)
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby"),
            _phys(-0.05, ems_mode="Standby"),
            _phys(
                -6.0,
                grid_out=5.5,
                soc=60.0,
                ems_mode="Command Discharging (ESS First)",
                discharge_limit_kw=expected_ac / settings.eta_discharge,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)

    intent = replace(
        _discharge_intent(power=6.8, export=True), expected_grid_kw_max=6.0
    )
    result = await controller.apply_intent(intent)

    assert result.control.failure_reason is None
    writes = [
        data
        for domain, service, data in result.service_calls
        if domain == "number"
        and service == "set_value"
        and data["entity_id"] == settings.battery_control_discharge_limit_entity
    ]
    expected_kw = math.floor(expected_ac / settings.eta_discharge * 1000) / 1000
    assert writes[-1]["value"] == expected_kw
    assert result.control.commanded_power_kw == expected_kw


@pytest.mark.asyncio
async def test_daylight_export_shares_inverter_with_pv_despite_house_load() -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings)
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby", pv_kw=2.0, load_kw=0.5),
            _phys(-0.05, ems_mode="Standby", pv_kw=2.0, load_kw=0.5),
            _phys(
                -4.5,
                grid_out=5.5,
                soc=60.0,
                ems_mode="Command Discharging (PV First)",
                discharge_limit_kw=4.0 / settings.eta_discharge,
                pv_kw=2.0,
                load_kw=0.5,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)

    intent = replace(
        _discharge_intent(power=6.8, export=True), expected_grid_kw_max=6.0
    )
    result = await controller.apply_intent(intent)

    assert result.control.failure_reason is None
    writes = [
        data
        for domain, service, data in result.service_calls
        if domain == "number"
        and service == "set_value"
        and data["entity_id"] == settings.battery_control_discharge_limit_entity
    ]
    assert writes[-1]["value"] == math.floor(4.0 / settings.eta_discharge * 1000) / 1000


@pytest.mark.parametrize("house,pv,ac_bound", [(5.0, 0.0, 6.6), (12.0, 1.0, 2.0)])
async def test_final_charge_write_uses_independent_live_bounds(
    monkeypatch, house, pv, ac_bound,
) -> None:
    settings = _settings(site_import_limit_kw=14.0, inverter_limit_kw=6.6,
                         battery_control_charge_strategy="pv_first",
                         battery_control_pv_first_verified=True,
                         battery_control_pv_first_night_verified=True)
    ha = _armed_ha(settings)
    controller = _stepping_controller(
        ha, FakePhysical([_phys(0.0, load_kw=house, pv_kw=pv)]), settings,
    )

    async def verified(*args, **kwargs):
        return True, None

    monkeypatch.setattr(controller, "_verify_charge_command", verified)
    result = await controller._command_charge(
        replace(_intent(power=8.8), charge_mode="Command Charging (PV First)"),
        "test", 0.0, cancel_event=None,
    )
    expected_kw = math.floor(ac_bound * settings.eta_charge * 1000) / 1000
    assert result.control.commanded_power_kw == expected_kw
    assert ha.calls[0][2]["value"] == expected_kw


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("field", ["load_power", "pv_power"])
@pytest.mark.parametrize("invalid", ["stale", "missing_timestamp", "missing_value", "nan"])
async def test_final_power_write_requires_fresh_headroom_evidence(
    monkeypatch, export, field, invalid,
) -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings)
    snapshot = _phys(0.0, pv_kw=1.0, load_kw=0.5)
    if invalid == "stale":
        setattr(snapshot, f"{field}_updated_at", snapshot.sampled_at - dt.timedelta(minutes=10))
    elif invalid == "missing_timestamp":
        setattr(snapshot, f"{field}_updated_at", None)
    else:
        setattr(snapshot, f"{field}_kw", None if invalid == "missing_value" else float("nan"))
    controller = _stepping_controller(
        ha, FakePhysical([snapshot], freeze_timestamps=True), settings,
    )
    failures = []

    async def fallback(command_id, reason, *args):
        failures.append(reason)
        return None

    monkeypatch.setattr(controller, "_failure_fallback", fallback)
    if export:
        await controller._command_discharge(
            _discharge_intent(power=2.0, export=True), "test", 0.0, cancel_event=None,
        )
    else:
        await controller._command_charge(_intent(power=2.0), "test", 0.0, cancel_event=None)
    assert failures == ["live_headroom_telemetry_unavailable"]
    assert not any(
        data["entity_id"] in {
            settings.battery_control_charge_limit_entity,
            settings.battery_control_discharge_limit_entity,
        }
        for _, _, data in ha.calls
    )


@pytest.mark.parametrize("fresh_report", [False, True])
async def test_live_headroom_uses_sensor_report_time_not_fetch_time(fresh_report) -> None:
    settings = _settings()
    now = dt.datetime.now(tz=dt.UTC)
    ha = FakeHa(states={
        entity: replace(
            _state(entity, value), last_updated=now - dt.timedelta(minutes=10),
            last_reported=now if fresh_report else None,
        )
        for entity, value in ((ENTITY_CONSUMED_POWER, "5.0"), (ENTITY_PV_POWER, "1.0"))
    })
    controller = SigenergyController(ha, settings)
    snapshot = await controller._read_physical()
    assert snapshot.sampled_at >= now
    assert controller._headroom_telemetry_fresh(snapshot) is fresh_report


async def test_live_headroom_accepts_pinned_zero_pv_when_load_is_fresh() -> None:
    settings = _settings()
    now = dt.datetime.now(tz=dt.UTC)
    ha = FakeHa(states={
        ENTITY_CONSUMED_POWER: replace(_state(ENTITY_CONSUMED_POWER, "0.5"), last_reported=now),
        ENTITY_PV_POWER: replace(
            _state(ENTITY_PV_POWER, "0.0"),
            last_updated=now - dt.timedelta(hours=3),
            last_reported=None,
        ),
    })
    controller = SigenergyController(ha, settings)

    snapshot = await controller._read_physical()

    assert controller._headroom_telemetry_fresh(snapshot) is True


@pytest.mark.asyncio
async def test_export_uses_pv_first_when_pv_is_producing() -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings)
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby", pv_kw=1.4),
            _phys(-0.05, ems_mode="Standby", pv_kw=1.4),
            _phys(
                -2.0,
                grid_out=1.5,
                soc=60.0,
                ems_mode="Command Discharging (PV First)",
                discharge_limit_kw=2.0,
                pv_kw=1.4,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)
    intent = replace(
        _discharge_intent(power=2.0, export=True), expected_grid_kw_max=6.0
    )
    result = await controller.apply_intent(intent)

    assert result.control.failure_reason is None
    options = [
        data["option"] for domain, _, data in result.service_calls if domain == "select"
    ]
    assert options[-1] == "Command Discharging (PV First)"


@pytest.mark.asyncio
async def test_export_blocked_when_export_gate_off_even_if_discharge_authorized() -> None:
    settings = _discharge_settings(battery_export_enabled=False)
    ha = _armed_ha(settings)
    physical = FakePhysical([_phys(-0.05, ems_mode="Standby")])
    controller = _stepping_controller(ha, physical, settings)
    result = await controller.apply_intent(_discharge_intent(power=2.0, export=True))

    assert result.control.failure_reason == "export_not_enabled"
    assert result.service_calls == []


@pytest.mark.asyncio
async def test_charge_to_discharge_reversal_passes_through_standby() -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings, remote="on")
    physical = FakePhysical(
        [
            _phys(0.5, ems_mode="Command Charging (Grid First)"),
            _phys(-0.05, ems_mode="Standby"),
            _phys(-0.05, ems_mode="Standby"),
            _phys(
                -1.0,
                grid_out=0.5,
                soc=50.0,
                ems_mode="Command Discharging (ESS First)",
                discharge_limit_kw=1.0,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)
    result = await controller.apply_intent(
        _discharge_intent(power=1.0, export=True), previous_direction=ControlDirection.CHARGE
    )

    assert result.control.physical_verified is True
    options = [
        data["option"] for domain, _, data in result.service_calls if domain == "select"
    ]
    assert options[0] == "Standby"
    assert options[-1] == "Command Discharging (ESS First)"


@pytest.mark.asyncio
async def test_same_direction_ramp_skips_standby_neutral_while_already_charging() -> None:
    settings = _settings()
    ha = _armed_ha(settings, remote="on")
    physical = FakePhysical(
        [
            _phys(
                0.8,
                grid_in=1.1,
                ems_mode="Command Charging (Grid First)",
                charge_limit_kw=0.8,
            ),
            _phys(
                1.3,
                grid_in=1.6,
                ems_mode="Command Charging (Grid First)",
                charge_limit_kw=1.3,
            ),
        ]
    )
    controller = _stepping_controller(ha, physical, settings)
    result = await controller.apply_intent(
        _intent(power=1.3), previous_direction=ControlDirection.CHARGE
    )

    assert result.control.failure_reason != "standby_physical_timeout"
    assert result.control.physical_verified is True
    options = [
        data["option"] for domain, _, data in result.service_calls if domain == "select"
    ]
    assert "Standby" not in options


@pytest.mark.asyncio
async def test_unverified_discharge_falls_back_to_local_control() -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings)
    # The inverter never enters the commanded discharge mode.
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby"),
            _phys(-0.05, ems_mode="Standby"),
        ]
    )
    controller = _stepping_controller(ha, physical, settings, step=0.5)
    result = await controller.apply_intent(_discharge_intent(power=1.0, export=True))

    assert result.control.observed_state is not ControllerState.ACTIVE_DISCHARGE
    assert result.trigger_failure_reason == "wrong_ems_mode"
    assert result.control.physical_verified is True
    assert ("switch", "turn_off") in [(d, s) for d, s, _ in result.service_calls]
    assert ha.states[settings.battery_control_remote_ems_switch_entity].state == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", [ControlDirection.CHARGE, ControlDirection.DISCHARGE])
@pytest.mark.parametrize("power", [0.0, 0.120000562, 0.1399])
async def test_below_minimum_command_never_writes_a_limit(direction, power) -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    ha = _armed_ha(settings)
    physical = FakePhysical([_phys(-0.05, ems_mode="Standby")])
    controller = _stepping_controller(ha, physical, settings)
    intent = _intent(
        direction=direction,
        power=power,
        grid_charge=direction is ControlDirection.CHARGE,
        export=direction is ControlDirection.DISCHARGE,
        cutoff=15.0 if direction is ControlDirection.DISCHARGE else 98.0,
    )
    result = await controller.apply_intent(intent)

    assert result.control.failure_reason == "commanded_power_below_deadband"
    assert result.service_calls == []


@pytest.mark.parametrize(
    "snapshot,export,expected",
    [
        (
            _phys(-1.0, soc=50.0, ems_mode="Standby", discharge_limit_kw=1.0),
            True,
            "wrong_ems_mode",
        ),
        (
            _phys(
                -1.0,
                grid_out=3.0,
                soc=50.0,
                ems_mode="Command Discharging (ESS First)",
                discharge_limit_kw=1.0,
            ),
            True,
            "grid_export_above_expected",
        ),
        (
            _phys(
                -1.0,
                grid_in=0.8,
                grid_out=1.0,
                soc=50.0,
                ems_mode="Command Discharging (ESS First)",
                discharge_limit_kw=1.0,
            ),
            True,
            "export_with_import_contradiction",
        ),
    ],
)
def test_discharge_sample_rejection_reasons(
    snapshot: PhysicalSnapshot, export: bool, expected: str
) -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    controller = _stepping_controller(_armed_ha(settings), FakePhysical([snapshot]), settings)
    mode = settings.battery_control_export_command_mode
    reason = controller._reject_discharge_sample(
        snapshot,
        _discharge_intent(power=1.0, export=export),
        min_kw=0.5,
        commanded_mode=mode,
        commanded_discharge_limit_kw=1.0,
        soc_floor_pct=15.0,
        command_started_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
    )
    assert reason == expected


@pytest.mark.parametrize("soc", [0.0, 0.5, 0.6])
def test_zero_discharge_floor_retains_verification_margin(soc: float) -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    snapshot = _phys(
        -1.0, grid_out=0.5, soc=soc,
        ems_mode=settings.battery_control_export_command_mode,
        discharge_limit_kw=1.0,
    )
    controller = _stepping_controller(_armed_ha(settings), FakePhysical([snapshot]), settings)
    reason = controller._reject_discharge_sample(
        snapshot,
        _discharge_intent(power=1.0, export=True, cutoff=0.0),
        min_kw=0.5,
        commanded_mode=settings.battery_control_export_command_mode,
        commanded_discharge_limit_kw=1.0,
        soc_floor_pct=0.0,
        command_started_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
    )
    assert reason == ("soc_floor_breached" if soc <= 0.5 else None)


def test_verified_discharge_is_accepted_when_site_load_absorbs_export() -> None:
    settings = _discharge_settings(battery_export_enabled=True)
    snapshot = _phys(
        -1.0,
        grid_in=0.4,
        grid_out=0.0,
        soc=50.0,
        ems_mode="Command Discharging (ESS First)",
        discharge_limit_kw=1.0,
    )
    controller = _stepping_controller(_armed_ha(settings), FakePhysical([snapshot]), settings)

    reason = controller._reject_discharge_sample(
        snapshot,
        _discharge_intent(power=1.0, export=True),
        min_kw=0.5,
        commanded_mode=settings.battery_control_export_command_mode,
        commanded_discharge_limit_kw=1.0,
        soc_floor_pct=15.0,
        command_started_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
    )

    assert reason is None


@pytest.mark.asyncio
async def test_characterized_charge_order_when_ack_reliable() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity,
                "Standby",
                attributes={"options": ["Standby", "Command Charging (Grid First)"]},
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    physical = FakePhysical(
        [
            _phys(-0.36, ems_mode="Standby"),
            _phys(0.05, ems_mode="Standby"),
            _phys(
                0.5,
                grid_in=0.9,
                soc=50.1,
                ems_mode="Command Charging (Grid First)",
                charge_limit_kw=0.5,
            ),
        ]
    )

    # Advance monotonic enough for waits to see successive physical samples once.
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.3
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.apply_intent(_intent(power=0.5))
    assert result.control.failure_reason is None
    assert result.control.physical_verified is True
    domains_services = [(d, s) for d, s, _ in result.service_calls]
    # Dormant Standby before enable; command mode after.
    assert ("select", "select_option") in domains_services
    assert ("switch", "turn_on") in domains_services
    assert domains_services.index(("select", "select_option")) < domains_services.index(
        ("switch", "turn_on")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reserve", [0.0, 10.0, 15.0])
async def test_fallback_turns_remote_ems_off(reserve: float) -> None:
    settings = _settings(battery_soc_min_pct=reserve)
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "on"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, "Command Charging (Grid First)"
            ),
        },
        number_register_ack_reliable=False,
    )
    physical = FakePhysical(
        [
            _phys(0.5, grid_in=0.8, ems_mode="Command Charging (Grid First)"),
            _phys(0.05, ems_mode="Standby"),
        ]
    )
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.5
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.fallback("test")
    assert ("switch", "turn_off") in [(d, s) for d, s, _ in result.service_calls]
    assert ha.states[settings.battery_control_remote_ems_switch_entity].state == "off"
    # HA number display defect is not treated as a failed restore.
    assert result.control.physical_verified is True
    assert result.control.observed_state.value == "DISARMED"
    assert (
        "number", "set_value",
        {"entity_id": settings.battery_control_discharge_cutoff_entity, "value": 0.0},
    ) in result.service_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "off_status",
    [AckStatus.ACKNOWLEDGED, AckStatus.UNACKNOWLEDGED, AckStatus.TRANSPORT_FAILURE,
     AckStatus.UNAVAILABLE],
)
async def test_fallback_standby_ack_failure_attempts_off_but_remains_unverified(
    off_status: AckStatus,
) -> None:
    settings = _settings()
    ha = _armed_ha(settings, remote="on")
    ha.select_ack = AckStatus.UNACKNOWLEDGED
    ha.switch_ack = off_status
    controller = SigenergyController(ha, settings)  # type: ignore[arg-type]
    cancelled = asyncio.Event()
    cancelled.set()

    result = await controller.fallback("test", cancel_event=cancelled)

    assert result.service_calls == ha.calls
    assert ha.calls[0][:2] == ("switch", "turn_off")
    if off_status is AckStatus.ACKNOWLEDGED:
        assert ha.calls[1][0] == "select"
        assert len([call for call in ha.calls if call[0] == "number"]) == 4
    else:
        assert all(call[:2] == ("switch", "turn_off") for call in ha.calls)
    assert result.control.entity_readback["remote_off_ack"] == off_status.value
    assert result.control.entity_readback["fallback_verified"] == "false"
    assert result.control.physical_verified is False
    assert result.control.failure_reason == (
        "fallback_standby_unacknowledged" if off_status is AckStatus.ACKNOWLEDGED
        else "fallback_remote_off_failed"
    )
    assert result.control.observed_state == ControllerState.LOCKOUT
    assert result.control.retries == 1
    assert result.lockout is True


@pytest.mark.asyncio
async def test_fallback_verified_requires_restores_and_local_behavior() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "on"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, "Command Charging (Grid First)"
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    physical = FakePhysical(
        [
            _phys(0.5, ems_mode="Command Charging (Grid First)"),
            _phys(0.05, ems_mode="Standby"),
        ]
    )
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.25
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.fallback("test")
    assert result.control.physical_verified is True
    assert result.control.observed_state.value == "DISARMED"
    assert result.lockout is False


@pytest.mark.asyncio
async def test_charge_rejects_export_while_charging() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity,
                "Standby",
                attributes={"options": ["Standby", "Command Charging (Grid First)"]},
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    physical = FakePhysical(
        [
            _phys(0.05, ems_mode="Standby"),
            _phys(0.05, ems_mode="Standby"),
            _phys(
                0.5,
                grid_in=0.2,
                grid_out=0.4,
                ems_mode="Command Charging (Grid First)",
                charge_limit_kw=0.5,
            ),
        ]
    )
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.5
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.apply_intent(_intent(power=0.5))
    assert result.control.physical_verified is False
    # The original command rejection must survive a failed fallback so operators can
    # distinguish the initiating fault from the fallback verification result.
    assert result.trigger_failure_reason in {
        "charge_with_export_contradiction",
        "unplanned_export",
    }
    assert result.control.failure_reason in {
        "charge_with_export_contradiction",
        "unplanned_export",
        "fallback_restores_unverified",
        "fallback_neutral_timeout",
        "fallback_local_behavior_unverified",
        "fallback_standby_unacknowledged",
        "fallback_remote_off_failed",
    } or (
        result.control.failure_reason is not None
        and (
            "charge_with_export" in result.control.failure_reason
            or "export" in result.control.failure_reason
            or result.control.failure_reason.startswith("fallback_")
        )
    )
    assert "command_physical_verification" in result.phase_timings_ms
    assert any(key.startswith("fallback_") for key in result.phase_timings_ms)


@pytest.mark.asyncio
async def test_charge_rejects_stale_pre_command_samples() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity,
                "Standby",
                attributes={"options": ["Standby", "Command Charging (Grid First)"]},
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    stale = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    physical = FakePhysical(
        [
            _phys(0.05, ems_mode="Standby"),
            _phys(0.05, ems_mode="Standby"),
            _phys(
                0.5,
                grid_in=0.9,
                ems_mode="Command Charging (Grid First)",
                charge_limit_kw=0.5,
                updated_at=stale,
            ),
        ],
        freeze_timestamps=True,
    )
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.5
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.apply_intent(_intent(power=0.5))
    assert result.control.physical_verified is False
    assert result.control.failure_reason is not None


def _stale_probe(
    *,
    command_started_at: dt.datetime,
    soc_age_s: float,
    battery_power_updated_at: dt.datetime | None = None,
    soc_updated_at: dt.datetime | None = None,
) -> PhysicalSnapshot:
    sampled_at = command_started_at + dt.timedelta(seconds=2)
    fresh = command_started_at + dt.timedelta(seconds=1)
    return PhysicalSnapshot(
        battery_power_kw=-1.0,
        grid_import_kw=0.0,
        grid_export_kw=0.0,
        soc_pct=99.9,
        ems_mode="Command Discharging (PV First)",
        sampled_at=sampled_at,
        battery_power_updated_at=battery_power_updated_at or fresh,
        grid_import_updated_at=fresh,
        grid_export_updated_at=fresh,
        soc_updated_at=(
            soc_updated_at
            if soc_updated_at is not None
            else sampled_at - dt.timedelta(seconds=soc_age_s)
        ),
    )


def _stale(
    controller: SigenergyController,
    sample: PhysicalSnapshot,
    started: dt.datetime,
    *,
    soc_headroom_pct: float = 80.0,
) -> str | None:
    return controller._reject_stale_sample(
        sample, started, soc_headroom_pct=soc_headroom_pct
    )


def test_soc_lagging_the_command_is_accepted_within_its_age_bound() -> None:
    # SoC emits only on a 0.1% change (~65s at 1 kW), far slower than the verification
    # deadline, so a pre-command SoC timestamp must not reject an otherwise sound sample.
    started = dt.datetime(2026, 8, 17, 18, 0, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(command_started_at=started, soc_age_s=120.0)

    assert sample.soc_updated_at is not None
    assert sample.soc_updated_at < started  # genuinely pre-command
    assert _stale(controller, sample, started) is None


def test_pinned_soc_far_from_cutoff_is_accepted() -> None:
    # 2026-08-19: SoC pinned at 100% for hours failed every cycle of a daylight export.
    # Age cannot tell "full and steady" from "feed dead"; battery power already proved
    # the integration is live, so accept the reading while it has headroom.
    started = dt.datetime(2026, 8, 17, 18, 0, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(command_started_at=started, soc_age_s=3600.0)

    assert _stale(controller, sample, started, soc_headroom_pct=80.0) is None


def test_pinned_soc_near_cutoff_is_rejected() -> None:
    started = dt.datetime(2026, 8, 17, 18, 0, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(command_started_at=started, soc_age_s=3600.0)

    assert _stale(controller, sample, started, soc_headroom_pct=2.0) == "stale_soc"


def test_fast_signals_still_must_be_post_command() -> None:
    started = dt.datetime(2026, 8, 17, 18, 0, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(
        command_started_at=started,
        soc_age_s=10.0,
        battery_power_updated_at=started - dt.timedelta(seconds=5),
    )

    assert _stale(controller, sample, started) == "stale_pre_command:battery_power"


def test_pre_write_power_cannot_verify_a_new_setpoint_even_within_old_skew() -> None:
    """Native report time now advances for unchanged power too (R4 correction)."""
    started = dt.datetime(2026, 8, 17, 23, 17, 24, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(
        command_started_at=started,
        soc_age_s=10.0,
        battery_power_updated_at=started - dt.timedelta(milliseconds=2),
    )
    sample.battery_power_kw = 0.813
    sample.grid_import_kw = 1.17
    sample.grid_import_updated_at = started - dt.timedelta(milliseconds=2)

    assert _stale(controller, sample, started) == "stale_pre_command:battery_power"


def test_pinned_zero_grid_export_may_predate_a_charge_command() -> None:
    started = dt.datetime(2026, 8, 17, 19, 31, 27, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(command_started_at=started, soc_age_s=10.0)
    sample.grid_export_kw = 0.0
    sample.grid_export_updated_at = started - dt.timedelta(seconds=8)

    assert _stale(controller, sample, started) is None


def test_nonzero_stale_grid_export_is_still_rejected() -> None:
    started = dt.datetime(2026, 8, 17, 19, 31, 27, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(command_started_at=started, soc_age_s=10.0)
    sample.grid_export_kw = 0.4
    sample.grid_export_updated_at = started - dt.timedelta(seconds=8)

    assert _stale(controller, sample, started) == "stale_pre_command:grid_export"


def test_missing_soc_timestamp_is_still_rejected() -> None:
    started = dt.datetime(2026, 8, 17, 18, 0, tzinfo=dt.UTC)
    controller = SigenergyController(FakeHa(), _settings())  # type: ignore[arg-type]
    sample = _stale_probe(command_started_at=started, soc_age_s=10.0)
    sample.soc_updated_at = None

    assert _stale(controller, sample, started) == "stale_timestamp_missing:soc"


@pytest.mark.asyncio
async def test_fallback_rejects_continued_charge_after_remote_off() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "on"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, "Command Charging (Grid First)"
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    # Neutral briefly for standby wait, then keep grid-charging after remote off.
    physical = FakePhysical(
        [
            _phys(0.05, ems_mode="Standby"),
            _phys(0.5, grid_in=0.9, ems_mode="Standby"),
        ]
    )
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.5
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.fallback("test")
    assert result.control.physical_verified is False
    assert result.control.failure_reason == "fallback_local_behavior_unverified"
    assert result.lockout is True


@pytest.mark.asyncio
async def test_fallback_accepts_local_self_consumption_discharge() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "on"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, "Standby"
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    physical = FakePhysical(
        [
            _phys(0.05, ems_mode="Standby"),
            _phys(-0.4, grid_in=0.0, ems_mode="Standby"),
        ]
    )
    ticks = {"n": 0.0}

    def mono() -> float:
        ticks["n"] += 0.5
        return ticks["n"]

    async def _sleep(_s: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=physical,
        sleep=_sleep,
        monotonic=mono,
    )
    result = await controller.fallback("test")
    assert result.control.physical_verified is True
    assert result.lockout is False


@pytest.mark.asyncio
async def test_fallback_skips_neutral_wait_when_remote_ems_is_already_off() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, "Standby"
            ),
        },
        number_register_ack_reliable=True,
        number_ack=AckStatus.ACKNOWLEDGED,
    )
    physical = FakePhysical([_phys(-0.4, grid_in=0.0, ems_mode="Standby")])
    controller = _controller(ha, physical, settings)

    result = await controller.fallback("already_local")

    assert result.control.physical_verified is True
    assert result.lockout is False
    assert result.service_calls[0][:2] == ("switch", "turn_off")
    assert not any(e["phase"].startswith("neutral_") for e in result.verification["timeline"])


@pytest.mark.asyncio
async def test_unknown_physical_state_does_not_command() -> None:
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "off"
            )
        }
    )
    physical = FakePhysical([_phys(None, grid_in=None, grid_out=None, soc=None)])
    controller = _controller(ha, physical, settings)
    result = await controller.apply_intent(_intent())
    assert result.control.failure_reason == "physical_state_unknown"
    assert result.service_calls == []


@pytest.mark.asyncio
async def test_fallback_ignores_cancel_and_still_turns_remote_ems_off() -> None:
    """Cancellation stops a command, never the emergency cleanup it requires."""
    settings = _settings()
    ha = FakeHa(
        states={
            settings.battery_control_remote_ems_switch_entity: _state(
                settings.battery_control_remote_ems_switch_entity, "on"
            ),
            settings.battery_control_mode_select_entity: _state(
                settings.battery_control_mode_select_entity, "Command Charging (Grid First)"
            ),
        },
        number_register_ack_reliable=False,
        honour_cancel=True,
    )
    cancel_event = asyncio.Event()
    cancel_event.set()
    ticks = {"value": 0.0}

    def monotonic() -> float:
        ticks["value"] += 0.5
        return ticks["value"]

    async def sleep(_seconds: float) -> None:
        return None

    controller = SigenergyController(
        ha,  # type: ignore[arg-type]
        settings,
        physical=FakePhysical([_phys(0.05, ems_mode="Standby")]),
        sleep=sleep,
        monotonic=monotonic,
    )
    result = await controller.fallback("cancelled_command", cancel_event=cancel_event)

    call_kinds = [(domain, service) for domain, service, _ in result.service_calls]
    assert ("switch", "turn_off") in call_kinds
    assert ha.states[settings.battery_control_remote_ems_switch_entity].state == "off"
    assert result.control.physical_verified is True
