"""Transactional Sigenergy adapter over Home Assistant control primitives.

Converts an authorized ``BatteryControlIntent`` into an ordered, idempotent, reversible
Remote EMS transaction. Primitives come from ``HaClient``; this module owns mode ordering
and physical verification against the verified control contract.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

from .battery_control import (
    BatteryControlIntent,
    ControlDirection,
    ControllerState,
    ControlResult,
    require_neutral_before_reversal,
)
from .battery_reserve import reserve_observation
from .capabilities import (
    EffectiveCapabilities,
    charge_command_limit_kw,
    export_command_limit_kw,
    resolve_capabilities,
)
from .config import (
    SIGENERGY_DISCHARGE_MODES,
    SIGENERGY_MODE_STANDBY,
    Settings,
)
from .ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    AckResult,
    AckStatus,
    HaClient,
)

logger = logging.getLogger(__name__)
T = TypeVar("T")

_STABLE_GOOD_SAMPLES = 3
_LOCAL_VERIFICATION_EVENT_LIMIT = 256
_NUMBER_WRITE_SENT = frozenset(
    {
        AckStatus.ACKNOWLEDGED,
        AckStatus.IDEMPOTENT_NOOP,
        AckStatus.VALUE_COERCED,
        AckStatus.UNACKNOWLEDGED,  # HA number display defect; physical verify is authoritative
    }
)


@dataclass(slots=True)
class PhysicalSnapshot:
    battery_power_kw: float | None
    grid_import_kw: float | None
    grid_export_kw: float | None
    soc_pct: float | None
    load_power_kw: float | None = None
    ems_mode: str | None = None
    pv_power_kw: float | None = None
    load_power_updated_at: dt.datetime | None = None
    pv_power_updated_at: dt.datetime | None = None
    sampled_at: dt.datetime | None = None
    battery_power_updated_at: dt.datetime | None = None
    grid_import_updated_at: dt.datetime | None = None
    grid_export_updated_at: dt.datetime | None = None
    soc_updated_at: dt.datetime | None = None
    charge_limit_kw: float | None = None
    discharge_limit_kw: float | None = None
    charge_cutoff_pct: float | None = None
    discharge_cutoff_pct: float | None = None
    ems_mode_updated_at: dt.datetime | None = None


class PhysicalReader(Protocol):
    async def read_physical(self) -> PhysicalSnapshot: ...


@dataclass
class SigenergyControlResult:
    control: ControlResult
    service_calls: list[tuple[str, str, dict]] = field(default_factory=list)
    ack_results: list[AckResult] = field(default_factory=list)
    lockout: bool = False
    # Keep the command rejection even when fallback replaces the public failure
    # code with its own verification result.
    trigger_failure_reason: str | None = None
    phase_timings_ms: dict[str, float] = field(default_factory=dict)
    verification: dict[str, object] = field(default_factory=dict)


class SigenergyController:
    """Ordered Remote EMS transactions for charge, discharge, and export.

    Each direction is gated by its own setting and verified against physical telemetry;
    an unverified command falls back to local control rather than staying committed.
    """

    def __init__(
        self,
        ha: HaClient,
        settings: Settings,
        *,
        capabilities: EffectiveCapabilities | None = None,
        physical: PhysicalReader | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        on_event: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self._ha = ha
        self._settings = settings
        self._capabilities = capabilities or _configured_capabilities(settings)
        self._physical = physical
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_direction = ControlDirection.IDLE
        self._service_calls: list[tuple[str, str, dict]] = []
        self._ack_results: list[AckResult] = []
        self._consecutive_failures = 0
        self._phase_timings_ms: dict[str, float] = {}
        self._on_event = on_event
        self._timeline: list[dict[str, object]] = []
        self._attempt_id: str | None = None
        self._attempt_started = time.perf_counter()
        self._last_verification_sample: dict[str, object] = {}
        self._command_verification: dict[str, object] = {}

    def _event(self, phase: str, **values: object) -> None:
        event = {"attempt_id": self._attempt_id, "phase": phase,
                 "at": dt.datetime.now(dt.UTC).isoformat(),
                 "sequence": len(self._timeline),
                 "elapsed_ms": (time.perf_counter() - self._attempt_started) * 1000,
                 **values}
        self._timeline.append(event)
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # instrumentation must never interrupt cleanup
                logger.exception("control diagnostic persistence failed")

    @property
    def remote_switch(self) -> str:
        return self._settings.battery_control_remote_ems_switch_entity

    @property
    def mode_select(self) -> str:
        return self._settings.battery_control_mode_select_entity

    async def apply_intent(
        self,
        intent: BatteryControlIntent,
        *,
        previous_direction: ControlDirection | None = None,
        cancel_event: asyncio.Event | None = None,
        continuation_mode: str | None = None,
    ) -> SigenergyControlResult:
        self._service_calls = []
        self._ack_results = []
        self._phase_timings_ms = {}
        self._command_verification = {}
        self._attempt_id = str(uuid.uuid4())
        self._attempt_started = time.perf_counter()
        self._timeline = []
        command_id = str(uuid.uuid4())
        t0 = time.perf_counter()
        prev = previous_direction if previous_direction is not None else self._last_direction

        if intent.direction == ControlDirection.FALLBACK:
            return await self.fallback("intent_fallback", command_id=command_id)

        if intent.pv_export:
            return await self._apply_pv_export(intent, command_id, t0, cancel_event)

        if intent.direction == ControlDirection.DISCHARGE and not intent.export:
            return self._fail(
                command_id,
                ControllerState.ARMED_IDLE,
                "non_export_discharge_unsupported",
                t0,
                lockout=False,
            )

        if intent.export:
            if not self._settings.battery_control_enabled:
                return self._fail(
                    command_id,
                    ControllerState.ARMED_IDLE,
                    "battery_control_disabled",
                    t0,
                    lockout=False,
                )
            if not self._settings.battery_export_enabled:
                return self._fail(
                    command_id,
                    ControllerState.ARMED_IDLE,
                    "export_not_enabled",
                    t0,
                    lockout=False,
                )

        if intent.direction == ControlDirection.CHARGE and intent.grid_charge:
            if intent.grid_charge and not self._settings.battery_control_grid_charge_enabled:
                return self._fail(
                    command_id,
                    ControllerState.ARMED_IDLE,
                    "grid_charge_not_enabled",
                    t0,
                )

        if (
            intent.direction in {ControlDirection.CHARGE, ControlDirection.DISCHARGE}
            and intent.requested_power_kw < self._settings.battery_control_min_command_kw
        ):
            # Writing a 0.0 power limit physically disables local charge/discharge
            # (see docs/sigenergy-control-contract.md), so never command one.
            return self._fail(
                command_id, ControllerState.ARMED_IDLE, "commanded_power_below_deadband", t0
            )

        physical = await self._read_physical()
        if continuation_mode is not None and (
            physical.ems_mode != continuation_mode
            or (intent.grid_charge and intent.charge_mode != continuation_mode)
        ):
            return await self._failure_fallback(
                command_id, "continuation_mode_changed", t0, cancel_event,
            )
        if continuation_mode is not None:
            capabilities = self._require_capabilities()
            if any(value is None or not math.isfinite(value) or value > limit for value, limit in (
                (physical.grid_import_kw, capabilities.grid_import_limit_kw),
                (physical.grid_export_kw, capabilities.grid_export_limit_kw),
            )):
                return await self._failure_fallback(
                    command_id, "continuation_grid_flow_invalid", t0, cancel_event,
                )
        if intent.direction == ControlDirection.CHARGE:
            from .charge_strategy import charge_mode, charge_strategy_blocker

            blocker = charge_strategy_blocker(
                self._settings, dt.datetime.now(dt.UTC),
                pv_kw=physical.pv_power_kw or 0.0, requested_kw=intent.requested_power_kw,
            )
            if not blocker and intent.charge_mode != charge_mode(self._settings):
                blocker = "charge_strategy_missing_or_changed"
            if blocker:
                return self._fail(command_id, ControllerState.ARMED_IDLE, blocker, t0)
        if physical.battery_power_kw is None:
            return self._fail(
                command_id, ControllerState.LOCKOUT, "physical_state_unknown", t0, lockout=True
            )

        # Direction reversal must pass through verified Standby/neutral.
        if require_neutral_before_reversal(prev, intent.direction):
            neutral = await self._enter_standby_neutral(cancel_event=cancel_event)
            if neutral.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
                return await self._failure_fallback(
                    command_id, "reversal_neutral_failed", t0, cancel_event
                )

        if intent.direction == ControlDirection.IDLE:
            result = await self._ensure_idle_local(cancel_event=cancel_event)
            self._last_direction = ControlDirection.IDLE
            return result

        # 1-3: Remote EMS off path — dormant Standby then configured limits.
        remote = await self._ha.get_state(self.remote_switch)
        if continuation_mode is not None and (remote is None or remote.state != "on"):
            return await self._failure_fallback(
                command_id, "continuation_remote_off", t0, cancel_event,
            )
        if remote is None or remote.state in {"unknown", "unavailable", None}:
            return self._fail(
                command_id, ControllerState.LOCKOUT, "remote_switch_unavailable", t0, lockout=True
            )

        if remote.state == "off":
            standby = await self._tracked_select(
                self.mode_select,
                SIGENERGY_MODE_STANDBY,
                cancel_event=cancel_event,
            )
            if standby.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
                return self._fail(
                    command_id,
                    ControllerState.LOCKOUT,
                    "dormant_standby_unacknowledged",
                    t0,
                    lockout=True,
                )
            limits = await self._write_configured_limits(cancel_event=cancel_event)
            if limits is not None:
                return limits

            enable = await self._tracked_switch(self.remote_switch, True, cancel_event=cancel_event)
            if enable.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
                return await self._failure_fallback(
                    command_id, "remote_ems_enable_failed", t0, cancel_event
                )

            # Require Standby while Remote EMS is on before commanding.
            standby_on = await self._tracked_select(
                self.mode_select,
                SIGENERGY_MODE_STANDBY,
                cancel_event=cancel_event,
            )
            if standby_on.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
                return await self._failure_fallback(
                    command_id, "standby_after_enable_failed", t0, cancel_event
                )

        # Recheck before every entry/update, including same-mode continuation.
        # A changed reserve restores locally and is reconciled with Remote EMS OFF.
        if not await self._backup_reserve_verified():
            return await self._failure_fallback(
                command_id, "backup_reserve_unverified", t0, cancel_event,
            )

        # First enable and charge↔discharge reversals must pass through Standby
        # idle. A same-direction ramp while Remote EMS is already on must not:
        # waiting for |P|≤0.12 kW aborts a live 0.8–2 kW charge every 30 s
        # (observed 2026-08-18 1c).
        continuing_same_direction = (
            remote.state == "on"
            and prev == intent.direction
            and intent.direction
            in {ControlDirection.CHARGE, ControlDirection.DISCHARGE}
        )
        if not continuing_same_direction:
            if not await self._wait_neutral(cancel_event=cancel_event):
                return await self._failure_fallback(
                    command_id, "standby_physical_timeout", t0, cancel_event
                )

        if intent.direction == ControlDirection.CHARGE:
            return await self._command_charge(
                intent, command_id, t0, cancel_event=cancel_event
            )
        if intent.direction == ControlDirection.DISCHARGE:
            return await self._command_discharge(
                intent, command_id, t0, cancel_event=cancel_event,
                continuation_mode=continuation_mode,
            )
        return self._fail(command_id, ControllerState.ARMED_IDLE, "unsupported_direction", t0)

    async def _command_charge(
        self,
        intent: BatteryControlIntent,
        command_id: str,
        t0: float,
        *,
        cancel_event: asyncio.Event | None,
    ) -> SigenergyControlResult:
        mode = intent.charge_mode
        if mode is None:
            return await self._failure_fallback(
                command_id, "charge_strategy_missing", t0, cancel_event
            )
        # Recheck live site and shared inverter headroom immediately before the write.
        physical = await self._read_physical()
        if not self._headroom_telemetry_fresh(physical):
            return await self._failure_fallback(
                command_id, "live_headroom_telemetry_unavailable", t0, cancel_event
            )
        assert physical.load_power_kw is not None and physical.pv_power_kw is not None
        capabilities = self._require_capabilities()
        charge_limit = charge_command_limit_kw(
            intent.requested_power_kw,
            capabilities,
            house_demand_kw=physical.load_power_kw,
            pv_power_kw=physical.pv_power_kw,
            eta_charge=self._settings.eta_charge,
        )
        from .charge_strategy import charge_mode, charge_strategy_blocker

        blocker = charge_strategy_blocker(
            self._settings, dt.datetime.now(dt.UTC),
            pv_kw=physical.pv_power_kw, requested_kw=charge_limit,
        )
        if mode != charge_mode(self._settings):
            blocker = "charge_strategy_missing_or_changed"
        if blocker:
            return await self._failure_fallback(command_id, blocker, t0, cancel_event)
        if charge_limit < self._settings.battery_control_min_command_kw:
            return await self._failure_fallback(
                command_id, "site_import_headroom_exhausted", t0, cancel_event
            )
        if (
            charge_limit / self._settings.eta_charge
            + physical.load_power_kw - physical.pv_power_kw
            < self._settings.battery_control_min_actionable_meter_effect_kw
        ):
            return await self._failure_fallback(
                command_id, "live_grid_charge_below_actionable_meter_effect", t0, cancel_event
            )
        ack = await self._tracked_number(
            self._settings.battery_control_charge_limit_entity,
            charge_limit,
            cancel_event=cancel_event,
        )
        if ack.status not in _NUMBER_WRITE_SENT:
            return await self._failure_fallback(
                command_id, "charge_limit_unacknowledged", t0, cancel_event
            )

        selected = await self._tracked_select(self.mode_select, mode, cancel_event=cancel_event)
        if selected.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
            return await self._failure_fallback(
                command_id, "command_mode_unacknowledged", t0, cancel_event
            )

        command_started = dt.datetime.now(tz=dt.UTC)
        verify_started = time.perf_counter()
        verified, verify_reason = await self._verify_charge_command(
            intent,
            min_kw=max(0.1, charge_limit * 0.5),
            commanded_mode=mode,
            commanded_charge_limit_kw=charge_limit,
            command_started_at=command_started,
            cancel_event=cancel_event,
        )
        self._phase_timings_ms["command_physical_verification"] = (
            time.perf_counter() - verify_started
        ) * 1000.0
        if not verified:
            return await self._failure_fallback(
                command_id, verify_reason or "no_physical_charge_response", t0, cancel_event
            )

        self._consecutive_failures = 0
        self._last_direction = ControlDirection.CHARGE
        return self._commanded(
            command_id,
            ControllerState.ACTIVE_CHARGE,
            mode,
            t0,
            commanded_power_kw=charge_limit,
        )

    async def _export_mode(self) -> tuple[str, PhysicalSnapshot]:
        """Choose the export discharge mode from measured PV.

        ESS First zeroes PV whenever it is producing, at any discharge limit, so under
        it a daylight export sells stored energy while discarding generation. PV First
        keeps PV on and exports PV plus battery. Missing/stale headroom evidence
        blocks the subsequent power write regardless of the selected mode.
        """
        s = self._settings
        physical = await self._read_physical()
        pv_kw = physical.pv_power_kw
        if pv_kw is not None and pv_kw > s.battery_control_export_pv_threshold_kw:
            return s.battery_control_export_pv_command_mode, physical
        return s.battery_control_export_command_mode, physical

    async def _command_discharge(
        self,
        intent: BatteryControlIntent,
        command_id: str,
        t0: float,
        *,
        cancel_event: asyncio.Event | None,
        continuation_mode: str | None = None,
    ) -> SigenergyControlResult:
        s = self._settings
        # Give the inverter the action-specific cut-off. Cut-off
        # enforcement is uncharacterized here, so physical verification below still
        # rejects samples that cross it.
        soc_floor_pct = max(intent.cutoff_soc_pct, 0.0)
        cutoff_ack = await self._tracked_number(
            s.battery_control_discharge_cutoff_entity,
            soc_floor_pct,
            cancel_event=cancel_event,
        )
        if cutoff_ack.status not in _NUMBER_WRITE_SENT:
            return await self._failure_fallback(
                command_id, "discharge_cutoff_unacknowledged", t0, cancel_event
            )

        mode, physical = await self._export_mode()
        if continuation_mode is not None and mode != continuation_mode:
            return await self._failure_fallback(
                command_id, "continuation_mode_changed", t0, cancel_event,
            )
        if mode not in SIGENERGY_DISCHARGE_MODES:
            return self._fail(command_id, ControllerState.ARMED_IDLE, "discharge_mode_invalid", t0)
        if not self._headroom_telemetry_fresh(physical):
            return await self._failure_fallback(
                command_id, "live_headroom_telemetry_unavailable", t0, cancel_event
            )
        assert physical.load_power_kw is not None and physical.pv_power_kw is not None
        capabilities = self._require_capabilities()
        meter_limit_kw = min(
            capabilities.grid_export_limit_kw,
            intent.expected_grid_kw_max
            if intent.expected_grid_kw_max is not None
            else capabilities.grid_export_limit_kw,
        )
        discharge_limit = export_command_limit_kw(
            intent.requested_power_kw,
            capabilities,
            house_demand_kw=physical.load_power_kw or 0.0,
            pv_power_kw=(physical.pv_power_kw or 0.0)
            if mode == s.battery_control_export_pv_command_mode else 0.0,
            eta_discharge=s.eta_discharge,
            meter_limit_kw=meter_limit_kw,
        )
        if discharge_limit < s.battery_control_min_command_kw:
            return await self._failure_fallback(
                command_id, "site_export_headroom_exhausted", t0, cancel_event
            )
        pv_contribution_kw = (
            physical.pv_power_kw if mode == s.battery_control_export_pv_command_mode else 0.0
        )
        if (
            intent.export
            and discharge_limit * s.eta_discharge + pv_contribution_kw - physical.load_power_kw
            < s.battery_control_min_actionable_meter_effect_kw
        ):
            return await self._failure_fallback(
                command_id, "live_export_below_actionable_meter_effect", t0, cancel_event
            )
        limit_ack = await self._tracked_number(
            s.battery_control_discharge_limit_entity,
            discharge_limit,
            cancel_event=cancel_event,
        )
        if limit_ack.status not in _NUMBER_WRITE_SENT:
            return await self._failure_fallback(
                command_id, "discharge_limit_unacknowledged", t0, cancel_event
            )

        selected = await self._tracked_select(self.mode_select, mode, cancel_event=cancel_event)
        if selected.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
            return await self._failure_fallback(
                command_id, "command_mode_unacknowledged", t0, cancel_event
            )

        command_started = dt.datetime.now(tz=dt.UTC)
        verify_started = time.perf_counter()
        verified, verify_reason = await self._verify_discharge_command(
            intent,
            min_kw=max(0.1, discharge_limit * 0.5),
            commanded_mode=mode,
            commanded_discharge_limit_kw=discharge_limit,
            soc_floor_pct=soc_floor_pct,
            command_started_at=command_started,
            cancel_event=cancel_event,
        )
        self._phase_timings_ms["command_physical_verification"] = (
            time.perf_counter() - verify_started
        ) * 1000.0
        if not verified:
            return await self._failure_fallback(
                command_id, verify_reason or "no_physical_discharge_response", t0, cancel_event
            )

        self._consecutive_failures = 0
        self._last_direction = ControlDirection.DISCHARGE
        return self._commanded(
            command_id,
            ControllerState.ACTIVE_DISCHARGE,
            mode,
            t0,
            commanded_power_kw=discharge_limit,
        )

    def _commanded(
        self,
        command_id: str,
        state: ControllerState,
        mode: str,
        t0: float,
        *,
        commanded_power_kw: float,
    ) -> SigenergyControlResult:
        return SigenergyControlResult(
            control=ControlResult(
                command_id=command_id,
                requested_state=state,
                observed_state=state,
                entity_readback={self.mode_select: mode},
                physical_verified=True,
                retries=0,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                failure_reason=None,
                lockout_reason=None,
                commanded_power_kw=commanded_power_kw,
            ),
            service_calls=list(self._service_calls),
            ack_results=list(self._ack_results),
            phase_timings_ms=dict(self._phase_timings_ms),
            verification={"command_verified": True, "recovery_verified": False,
                          "attempt_id": self._attempt_id,
                          "command": dict(self._command_verification)},
        )

    async def _apply_pv_export(
        self, intent: BatteryControlIntent, command_id: str, t0: float,
        cancel_event: asyncio.Event | None,
    ) -> SigenergyControlResult:
        from .pv_export import (
            CeilingSettling,
            charge_ceiling_pct,
            observation_entities,
            observe,
            power_report_at,
        )

        s = self._settings
        if not s.battery_actuation_live or not s.battery_export_enabled:
            return self._fail(command_id, ControllerState.ARMED_IDLE, "export_not_enabled", t0)
        reason: str | None = "pv_export_verification_timeout"
        try:
            # OFF first, with no ON path. The ordinary fallback and independent
            # watchdog restore this persistent global ceiling on loss of ownership.
            async with asyncio.timeout(s.battery_control_command_timeout_seconds):
                if cancel_event is not None and cancel_event.is_set():
                    raise ValueError("pv_export_cancelled")
                if dt.datetime.now(dt.UTC) >= intent.expiry:
                    raise ValueError("pv_export_interval_expired")
                ack = await self._tracked_switch(
                    self.remote_switch, False, cancel_event=cancel_event,
                )
                if ack.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
                    raise ValueError("pv_export_off_unacknowledged")
                states = await self._ha.get_states(observation_entities(s))
                soc_state = states.get(ENTITY_SOC)
                soc = soc_state.as_float() if soc_state else None
                source = (soc_state.last_reported or soc_state.last_updated) if soc_state else None
                report_at = power_report_at(states)
                now = dt.datetime.now(dt.UTC)
                if (soc is None or source is None or source > now or report_at is None
                        or not 0 <= (now - report_at).total_seconds()
                        <= s.battery_control_max_telemetry_age_seconds):
                    raise ValueError("pv_export_soc_stale_or_missing")
                cutoff = charge_ceiling_pct(soc, s)
                self._event("pv_export_ceiling_selected", soc_pct=soc,
                            cutoff_soc_pct=cutoff, expiry=intent.expiry.isoformat())
                ack = await self._tracked_select(self.mode_select, SIGENERGY_MODE_STANDBY,
                                                 cancel_event=cancel_event)
                if ack.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
                    raise ValueError("pv_export_standby_unacknowledged")
                for entity, value in self._local_restore_pairs():
                    ack = await self._tracked_number(
                        entity,
                        cutoff if entity == s.battery_control_charge_cutoff_entity else value,
                        cancel_event=cancel_event,
                    )
                    if ack.status not in _NUMBER_WRITE_SENT:
                        raise ValueError("pv_export_configuration_write_failed")
            if not await self._reconcile_backup_reserve(cancel_event=cancel_event):
                raise ValueError("backup_reserve_unverified")
            requested_at = dt.datetime.now(dt.UTC)
            settling = CeilingSettling(requested_at, soc)
            previous_source = None
            samples = 0
            async with asyncio.timeout(s.battery_control_physical_verify_timeout_seconds):
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ValueError("pv_export_cancelled")
                    now = dt.datetime.now(dt.UTC)
                    if now >= intent.expiry:
                        raise ValueError("pv_export_interval_expired")
                    states = await self._ha.get_states(observation_entities(s))
                    reason, evidence = observe(
                        states, settings=s, capabilities=self._require_capabilities(),
                        cutoff=cutoff,
                        now=dt.datetime.now(dt.UTC), requested_at=requested_at,
                    )
                    source = power_report_at(states)
                    evidence["settling"] = settling.observe(states, s, dt.datetime.now(dt.UTC))
                    if reason:
                        samples = 0
                    elif source is not None and (
                        previous_source is None or source > previous_source
                    ):
                        samples += 1
                    self._command_verification = {**evidence, "samples": samples,
                                                  "rejection_reason": reason}
                    if source != previous_source:
                        self._event("pv_export_observation", **self._command_verification)
                        previous_source = source
                    if samples >= _STABLE_GOOD_SAMPLES:
                        logger.info("PV surplus export active: ceiling=%.1f%%, behavior=%s",
                                    cutoff, evidence.get("behavior"))
                        if evidence.get("warnings"):
                            logger.warning("PV surplus export admitted with warnings: %s",
                                           evidence["warnings"])
                        return SigenergyControlResult(
                            control=ControlResult(
                                command_id=command_id,
                                requested_state=ControllerState.LOCAL_PV_EXPORT,
                                observed_state=ControllerState.LOCAL_PV_EXPORT,
                                entity_readback={self.remote_switch: "off",
                                                 s.battery_control_charge_cutoff_entity: cutoff},
                                physical_verified=True, retries=0,
                                latency_ms=(time.perf_counter() - t0) * 1000,
                                failure_reason=None, lockout_reason=None,
                            ),
                            service_calls=list(self._service_calls),
                            ack_results=list(self._ack_results),
                            verification={"command_verified": True, "pv_export": evidence,
                                          "charge_ceiling_pct": cutoff},
                        )
                    await self._sleep(s.battery_control_command_poll_seconds)
        except (TimeoutError, ValueError) as exc:
            if isinstance(exc, ValueError):
                reason = str(exc)
        return await self._failure_fallback(
            command_id, reason or "pv_export_verification_timeout", t0, cancel_event,
            verify_charge_ceiling=True,
        )

    async def fallback(
        self,
        reason: str,
        *,
        command_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        verify_charge_ceiling: bool = False,
    ) -> SigenergyControlResult:
        self._attempt_id = str(uuid.uuid4())
        self._attempt_started = time.perf_counter()
        self._timeline = []
        self._event("restore_start", reason=reason)
        started = time.perf_counter()
        requested_at = dt.datetime.now(dt.UTC)
        try:
            result = await self._fallback(reason, command_id=command_id)
            if verify_charge_ceiling and result.control.physical_verified:
                # An idle battery cannot prove that a persistent charge ceiling was
                # restored. Require the actual expected value alongside the fresh
                # physical reports already verified above. HA suppresses updates
                # for unchanged settings, including a successful idempotent retry.
                s = self._settings
                async with asyncio.timeout(s.battery_control_command_timeout_seconds):
                    states = await self._ha.get_states([s.battery_control_charge_cutoff_entity])
                state = states.get(s.battery_control_charge_cutoff_entity)
                value = state.as_float() if state else None
                source = (state.last_reported or state.last_updated) if state else None
                expected = s.local_restore_values()[2]
                verified = bool(value is not None and math.isfinite(value)
                                and abs(value - expected) <= 0.05
                                and source is not None
                                and source <= dt.datetime.now(dt.UTC))
                self._event("charge_ceiling_restore_readback", verified=verified,
                            expected_pct=expected, observed_pct=value,
                            requested_at=requested_at.isoformat(),
                            read_at=dt.datetime.now(dt.UTC).isoformat(),
                            fresh_local_power_verified=True,
                            source_at=source.isoformat() if source else None)
                if not verified:
                    result = self._fallback_incomplete(
                        command_id or str(uuid.uuid4()), reason,
                        "fallback_charge_ceiling_unverified", started, {}, lockout=True,
                    )
        except (Exception, asyncio.CancelledError) as exc:
            # A failed read/ack must not bypass OFF. This is independently bounded
            # even if an HA primitive has failed before installing its own timeout.
            failure = f"restore_exception:{type(exc).__name__}"
            self._event("restore_exception", error=failure)
            try:
                self._event("emergency_off_request")
                async with asyncio.timeout(self._settings.battery_control_command_timeout_seconds):
                    await self._ha.call_service(
                        "switch", "turn_off", {"entity_id": self.remote_switch}
                    )
                self._event("emergency_off", sent=True)
            except (Exception, asyncio.CancelledError) as off_exc:
                self._event("emergency_off", sent=False, error=type(off_exc).__name__)
            result = self._fallback_incomplete(
                command_id or str(uuid.uuid4()), reason, failure, started, {}, lockout=True
            )
        self._event("restore_end", verified=result.control.physical_verified,
                    failure_reason=result.control.failure_reason)
        result.verification = {
            "attempt_id": self._attempt_id,
            "configuration_verified": next((event["verified"] for event in self._timeline
                                             if event["phase"] == "configuration_readback"), None),
            "physical_verified": result.control.physical_verified,
            "recovery_verified": result.control.physical_verified,
            "restore_sequence": "off_first",
            "neutral_verified": (True if any(e["phase"] == "neutral_sample" for e in self._timeline)
                                 else False if any(e["phase"] == "neutral_timeout"
                                                   for e in self._timeline) else None),
            "local_behavior_verified": result.control.physical_verified,
            "verification_method": (
                "fresh_local_power" if result.control.physical_verified else None
            ),
            "timeline": list(self._timeline),
            "phase_timings_ms": dict(result.phase_timings_ms),
        }
        logger.log(logging.INFO if result.control.physical_verified else logging.WARNING,
                   "battery restore: action_id=%s attempt_id=%s verified=%s failure=%s",
                   command_id, self._attempt_id, result.control.physical_verified,
                   result.control.failure_reason)
        return result

    async def _fallback(
        self,
        reason: str,
        *,
        command_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> SigenergyControlResult:
        """OFF first, then dormant Standby, explicit limits and fresh local behavior.

        Never wait for neutral or increase limits while remote control still owns
        the inverter. OFF alone does not complete recovery. Entry/reversal still
        requires physical Standby-neutral verification.
        """
        self._service_calls = []
        self._ack_results = []
        self._phase_timings_ms = {}
        # Once fallback has begun, a cancelled command must not cancel fail-safe cleanup.
        # Each restoration step is still bounded by its own acknowledgement/physical timeout.
        cancel_event = None
        command_id = command_id or str(uuid.uuid4())
        t0 = time.perf_counter()
        evidence: dict[str, object] = {"attempted": True, "reason": reason}

        async with asyncio.timeout(self._settings.battery_control_command_timeout_seconds):
            off = await self._tracked_switch(self.remote_switch, False, cancel_event=None)
        evidence["remote_off_ack"] = off.status.value
        if off.status not in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
            # Even an unavailable readback must not suppress a best-effort OFF.
            # No limit/mode writes follow until a later attempt acknowledges OFF.
            self._event("emergency_off_request")
            async with asyncio.timeout(self._settings.battery_control_command_timeout_seconds):
                await self._ha.call_service("switch", "turn_off", {"entity_id": self.remote_switch})
            self._service_calls.append(("switch", "turn_off", {"entity_id": self.remote_switch}))
            self._event("emergency_off", sent=True)
            return self._fallback_incomplete(
                command_id, reason, "fallback_remote_off_failed", t0, evidence, lockout=True,
            )

        if await self._local_configuration_correct():
            evidence["already_local"] = True
            self._event("configuration_readback", verified=True)
            local_ok = await self._wait_local_after_fallback(cancel_event=None)
            evidence["local_behavior_ok"] = local_ok
            if local_ok:
                return self._local_result(command_id, t0, evidence)
            return self._fallback_incomplete(
                command_id, reason, "fallback_local_behavior_unverified", t0, evidence,
                lockout=True,
            )

        standby = await self._tracked_select(
            self.mode_select, SIGENERGY_MODE_STANDBY, cancel_event=None,
        )
        evidence["standby_ack"] = standby.status.value

        restore_failure = await self._restore_local_limits_verified(cancel_event=cancel_event)
        evidence["restore_failure"] = restore_failure
        if restore_failure is not None or standby.status not in {
            AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP,
        }:
            return self._fallback_incomplete(
                command_id,
                reason,
                f"fallback_restore_failed:{restore_failure}" if restore_failure
                else "fallback_standby_unacknowledged",
                t0,
                evidence,
                lockout=True,
            )
        self._event("configuration_restore", writes_sent=True, standby_ack=standby.status.value)

        local_started = time.perf_counter()
        local_ok = await self._wait_local_after_fallback(cancel_event=cancel_event)
        self._phase_timings_ms["fallback_local_verification"] = (
            time.perf_counter() - local_started
        ) * 1000.0
        evidence["local_behavior_ok"] = local_ok
        if not local_ok:
            return self._fallback_incomplete(
                command_id,
                reason,
                "fallback_local_behavior_unverified",
                t0,
                evidence,
                lockout=True,
            )

        self._last_direction = ControlDirection.FALLBACK
        return self._local_result(command_id, t0, evidence)

    def _local_result(
        self, command_id: str, t0: float, evidence: dict[str, object]
    ) -> SigenergyControlResult:
        return SigenergyControlResult(
            control=ControlResult(
                command_id=command_id,
                requested_state=ControllerState.FALLBACK,
                observed_state=ControllerState.DISARMED,
                entity_readback={
                    self.remote_switch: "off",
                    "fallback_verified": "true",
                    "standby_ack": str(evidence.get("standby_ack")),
                    "neutral_ok": str(evidence.get("neutral_ok")),
                    "local_behavior_ok": str(evidence.get("local_behavior_ok")),
                },
                physical_verified=True,
                retries=0,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                failure_reason=None,
                lockout_reason=None,
            ),
            service_calls=list(self._service_calls),
            ack_results=list(self._ack_results),
            phase_timings_ms=dict(self._phase_timings_ms),
        )

    async def _local_configuration_correct(self) -> bool:
        """Read-only fast path for the healthy LOCAL_MSC steady state."""
        entity_ids = [
            self.remote_switch,
            ENTITY_EMS_MODE,
            *(entity_id for entity_id, _ in self._local_restore_pairs()),
        ]
        states = await self._ha.get_states(entity_ids)
        remote = states.get(self.remote_switch)
        work_mode = states.get(ENTITY_EMS_MODE)
        if remote is None or remote.state != "off":
            return False
        if work_mode is None or work_mode.state != "Maximum Self Consumption":
            return False
        mode = await self._ha.get_state(self.mode_select)
        if mode is None or mode.state != SIGENERGY_MODE_STANDBY:
            return False
        for entity_id, expected in self._local_restore_pairs():
            state = states.get(entity_id)
            value = state.as_float() if state else None
            if value is None or abs(value - expected) > 0.05:
                return False
        return await self._backup_reserve_verified()

    async def _backup_reserve_verified(self) -> bool:
        entity = self._settings.battery_control_backup_soc_entity
        if not entity:
            return True
        async with asyncio.timeout(self._settings.battery_control_command_timeout_seconds):
            states = await self._ha.get_states([entity])
        state = states.get(entity)
        evidence = reserve_observation(state, self._settings, dt.datetime.now(dt.UTC))
        self._event("backup_reserve_readback", **evidence)
        return bool(evidence["verified"])

    async def _reconcile_backup_reserve(self, *, cancel_event: asyncio.Event | None) -> bool:
        """Write only with Remote EMS OFF, then require actual fresh value readback.

        Idle power cannot prove a reserve setting. A number write acknowledgement
        (including the integration's UNACKNOWLEDGED display defect) is not enough.
        """
        s = self._settings
        if not s.battery_control_backup_soc_entity or await self._backup_reserve_verified():
            return True
        async with asyncio.timeout(s.battery_control_command_timeout_seconds):
            remote = await self._ha.get_state(self.remote_switch)
        if remote is None or remote.state != "off":
            return False
        ack = await self._tracked_number(
            s.battery_control_backup_soc_entity, s.battery_soc_min_pct,
            cancel_event=cancel_event,
        )
        if ack.status not in _NUMBER_WRITE_SENT:
            return False
        deadline = self._monotonic() + s.battery_control_command_timeout_seconds
        try:
            async with asyncio.timeout(s.battery_control_command_timeout_seconds):
                while self._monotonic() < deadline:
                    if cancel_event is not None and cancel_event.is_set():
                        return False
                    if await self._backup_reserve_verified():
                        return True
                    await self._sleep(s.battery_control_command_poll_seconds)
        except TimeoutError:
            pass
        return False

    async def _write_configured_limits(
        self, *, cancel_event: asyncio.Event | None
    ) -> SigenergyControlResult | None:
        """Write explicit local/global limits. Never use HA displayed 0.0 as originals."""
        s = self._settings
        charge_kw, discharge_kw, charge_cutoff, discharge_cutoff = s.local_restore_values()
        pairs = [
            (s.battery_control_charge_limit_entity, charge_kw),
            (s.battery_control_discharge_limit_entity, discharge_kw),
            (s.battery_control_charge_cutoff_entity, charge_cutoff),
            (s.battery_control_discharge_cutoff_entity, discharge_cutoff),
        ]
        for entity_id, value in pairs:
            ack = await self._tracked_number(entity_id, value, cancel_event=cancel_event)
            if ack.status not in _NUMBER_WRITE_SENT:
                return SigenergyControlResult(
                    control=ControlResult(
                        command_id=str(uuid.uuid4()),
                        requested_state=ControllerState.PREFLIGHT,
                        observed_state=ControllerState.DISARMED,
                        entity_readback={},
                        physical_verified=False,
                        retries=0,
                        latency_ms=0.0,
                        failure_reason="UNACKNOWLEDGED_LIMIT",
                        lockout_reason=None,
                    ),
                    service_calls=list(self._service_calls),
                    ack_results=list(self._ack_results),
                )
        if not await self._reconcile_backup_reserve(cancel_event=cancel_event):
            return self._fail(
                str(uuid.uuid4()), ControllerState.DISARMED, "backup_reserve_unverified",
                time.perf_counter(), lockout=True,
            )
        return None

    async def _restore_local_limits_verified(
        self, *, cancel_event: asyncio.Event | None
    ) -> str | None:
        """Attempt every explicit restore even if an earlier acknowledgement fails."""
        failure = None
        for entity_id, value in self._local_restore_pairs():
            ack = await self._tracked_number(entity_id, value, cancel_event=cancel_event)
            if ack.status not in _NUMBER_WRITE_SENT and failure is None:
                failure = entity_id
        if not await self._reconcile_backup_reserve(cancel_event=cancel_event):
            failure = failure or "backup_reserve_unverified"
        return failure

    def _local_restore_pairs(self) -> tuple[tuple[str, float], ...]:
        s = self._settings
        charge_kw, discharge_kw, charge_cutoff, discharge_cutoff = s.local_restore_values()
        return (
            (s.battery_control_charge_limit_entity, charge_kw),
            (s.battery_control_discharge_limit_entity, discharge_kw),
            (s.battery_control_charge_cutoff_entity, charge_cutoff),
            (
                s.battery_control_discharge_cutoff_entity,
                discharge_cutoff,
            ),
        )

    async def _enter_standby_neutral(self, *, cancel_event: asyncio.Event | None) -> AckResult:
        ack = await self._tracked_select(
            self.mode_select,
            SIGENERGY_MODE_STANDBY,
            cancel_event=cancel_event,
        )
        if ack.status in {AckStatus.ACKNOWLEDGED, AckStatus.IDEMPOTENT_NOOP}:
            await self._wait_neutral(cancel_event=cancel_event)
        return ack

    async def _ensure_idle_local(
        self, *, cancel_event: asyncio.Event | None
    ) -> SigenergyControlResult:
        return await self.fallback("idle", cancel_event=cancel_event)

    async def _wait_neutral(self, *, cancel_event: asyncio.Event | None) -> bool:
        self._last_verification_sample = {}
        try:
            async with asyncio.timeout(
                self._settings.battery_control_physical_verify_timeout_seconds
            ):
                return await self._poll_neutral(cancel_event=cancel_event)
        except TimeoutError:
            self._event("neutral_timeout", read_deadline_expired=True,
                        last_sample=self._last_verification_sample)
            return False

    async def _poll_neutral(self, *, cancel_event: asyncio.Event | None) -> bool:
        band = self._settings.battery_control_standby_neutral_band_kw
        timeout = self._settings.battery_control_physical_verify_timeout_seconds
        deadline = self._monotonic() + timeout
        requested_at = dt.datetime.now(dt.UTC)
        self._last_verification_sample = {"requested_at": requested_at.isoformat(),
                                          "band_kw": band, "timeout_seconds": timeout}
        self._event("neutral_start", **self._last_verification_sample)
        last_sample: dict[str, object] = {}
        previous_report: tuple[object, object] | None = None
        observations = 0
        while self._monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return False
            physical = await self._verification_read("physical", self._read_physical())
            if not last_sample:
                self._event("neutral_first_read", **self._power_evidence(physical))
            last_sample = self._power_evidence(physical)
            freshness = self._power_predicate(
                physical.battery_power_kw, physical.battery_power_updated_at, requested_at
            )
            rejection = freshness["rejection_reason"]
            if rejection is None and abs(physical.battery_power_kw or 0.0) > band:
                rejection = "outside_neutral_band"
            self._last_verification_sample.update(
                last_sample, battery_freshness=freshness, rejection_reason=rejection,
            )
            report = (physical.battery_power_updated_at, physical.battery_power_kw)
            if report != previous_report and observations < 256:
                observations += 1
                self._event("neutral_observation", **self._last_verification_sample)
                previous_report = report
            if rejection is None:
                self._event("neutral_sample", **self._power_evidence(physical))
                return True
            await self._sleep(0.2)
        self._event("neutral_timeout", last_sample=self._last_verification_sample)
        return False

    async def _verification_read(self, phase: str, read: Awaitable[T]) -> T:
        """Keep pending-read evidence in memory; persist only observations or timeout."""
        started = time.perf_counter()
        self._last_verification_sample.update(
            pending_read=phase, read_started_at=dt.datetime.now(dt.UTC).isoformat(),
        )
        result = await read
        self._last_verification_sample.update(
            pending_read=None, last_read_phase=phase,
            read_duration_ms=(time.perf_counter() - started) * 1000,
        )
        durations = self._last_verification_sample.get("read_durations_ms")
        if isinstance(durations, dict):
            self._last_verification_sample["read_durations_ms"] = {
                **durations, phase: self._last_verification_sample["read_duration_ms"],
            }
        return result

    def _power_predicate(
        self, value: float | None, source_at: dt.datetime | None, since: dt.datetime,
    ) -> dict[str, object]:
        age = (dt.datetime.now(dt.UTC) - source_at).total_seconds() if source_at else None
        finite = value is not None and math.isfinite(value)
        post_request = source_at is not None and source_at >= since
        fresh = age is not None and 0 <= age <= (
            self._settings.battery_control_max_telemetry_age_seconds
        )
        rejection = (
            "power_missing_or_nonfinite" if not finite else
            "source_timestamp_missing" if source_at is None else
            "source_timestamp_future" if age is not None and age < 0 else
            "source_pre_request" if not post_request else
            "source_stale" if not fresh else None
        )
        return {"finite": finite, "post_request": post_request, "fresh": fresh,
                "source_at": source_at.isoformat() if source_at else None,
                "age_seconds": age, "rejection_reason": rejection}

    @staticmethod
    def _power_evidence(physical: PhysicalSnapshot) -> dict[str, object]:
        now = dt.datetime.now(dt.UTC)
        def finite(value: float | None) -> float | None:
            return value if value is not None and math.isfinite(value) else None

        return {
            "battery_kw": finite(physical.battery_power_kw),
            "grid_import_kw": finite(physical.grid_import_kw),
            "grid_export_kw": finite(physical.grid_export_kw),
            "load_kw": finite(physical.load_power_kw),
            "pv_kw": finite(physical.pv_power_kw),
            "soc_pct": finite(physical.soc_pct),
            "command_mode": physical.ems_mode,
            "charge_limit_kw": finite(physical.charge_limit_kw),
            "discharge_limit_kw": finite(physical.discharge_limit_kw),
            "charge_cutoff_pct": finite(physical.charge_cutoff_pct),
            "discharge_cutoff_pct": finite(physical.discharge_cutoff_pct),
            "source_times": {
                channel: source.isoformat() if source else None
                for channel, source in (
                    ("battery", physical.battery_power_updated_at),
                    ("grid_import", physical.grid_import_updated_at),
                    ("grid_export", physical.grid_export_updated_at),
                    ("load", physical.load_power_updated_at),
                    ("pv", physical.pv_power_updated_at),
                    ("soc", physical.soc_updated_at),
                    ("command_mode", physical.ems_mode_updated_at),
                )
            },
            "source_at": (physical.battery_power_updated_at.isoformat()
                          if physical.battery_power_updated_at else None),
            "age_seconds": ((now - physical.battery_power_updated_at).total_seconds()
                            if physical.battery_power_updated_at else None),
            "grid_source_at": (physical.grid_import_updated_at.isoformat()
                               if physical.grid_import_updated_at else None),
            "grid_age_seconds": ((now - physical.grid_import_updated_at).total_seconds()
                                 if physical.grid_import_updated_at else None),
        }

    async def _wait_local_after_fallback(self, *, cancel_event: asyncio.Event | None) -> bool:
        started = time.perf_counter()
        self._last_verification_sample = {}
        try:
            async with asyncio.timeout(
                self._settings.battery_control_physical_verify_timeout_seconds
            ):
                return await self._poll_local_after_fallback(cancel_event=cancel_event)
        except TimeoutError:
            self._last_verification_sample.update(
                verification_elapsed_ms=(time.perf_counter() - started) * 1000,
                deadline_remaining_seconds=0.0,
            )
            self._event("local_power_timeout", read_deadline_expired=True,
                        samples=self._last_verification_sample.get("samples", 0),
                        last_sample=self._last_verification_sample)
            return False
        finally:
            self._phase_timings_ms["fallback_local_verification"] = (
                time.perf_counter() - started
            ) * 1000

    async def _poll_local_after_fallback(self, *, cancel_event: asyncio.Event | None) -> bool:
        """Require Remote EMS off plus bounded battery activity after fallback."""
        band = self._settings.battery_control_standby_neutral_band_kw
        timeout = self._settings.battery_control_physical_verify_timeout_seconds
        verification_started = time.perf_counter()
        deadline = self._monotonic() + timeout
        good = 0
        requested_at = dt.datetime.now(dt.UTC)
        previous_source: dt.datetime | None = None
        previous_observation: tuple[object, ...] | None = None
        events_emitted = events_suppressed = streak_resets = 0
        first_physical_read = True
        self._event("local_power_start", timeout_seconds=timeout)
        self._last_verification_sample = {
            "requested_at": requested_at.isoformat(), "timeout_seconds": timeout,
            "band_kw": band, "samples": 0, "required_samples": _STABLE_GOOD_SAMPLES,
            "remote_ems": None, "work_mode": None, "battery_freshness": None,
            "grid_freshness": None, "last_counted_source_at": None,
            "diagnostic_events_emitted": 0, "diagnostic_events_suppressed": 0,
            "streak_resets": 0,
        }

        def observe(samples_before: int, rejections: list[str]) -> None:
            nonlocal previous_observation, events_emitted, events_suppressed, streak_resets
            sample = self._last_verification_sample
            elapsed = time.perf_counter() - verification_started
            reset = samples_before > 0 and good == 0
            if reset:
                streak_resets += 1
            sample.update(
                samples_before=samples_before, sample_counted=good > samples_before,
                streak_reset=reset, streak_resets=streak_resets,
                verification_elapsed_ms=elapsed * 1000,
                deadline_remaining_seconds=max(0.0, timeout - elapsed),
            )
            signature = tuple(sample.get(key) for key in (
                "remote_ems", "work_mode", "source_at", "battery_kw",
                "grid_source_at", "grid_import_kw", "samples",
            )) + (tuple(rejections),)
            if signature == previous_observation:
                return
            previous_observation = signature
            phases = ["local_observation"]
            if reset:
                phases.append("local_streak_reset")
            for phase in phases:
                if events_emitted < _LOCAL_VERIFICATION_EVENT_LIMIT:
                    events_emitted += 1
                    sample["diagnostic_events_emitted"] = events_emitted
                    self._event(phase, **sample)
                else:
                    events_suppressed += 1
                    sample["diagnostic_events_suppressed"] = events_suppressed

        while self._monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return False
            samples_before = good
            self._last_verification_sample.update(
                read_durations_ms={}, power_observed_this_iteration=False,
                samples_before=good, sample_counted=False, streak_reset=False,
            )
            remote = await self._verification_read("remote_ems", self._ha.get_state(
                self.remote_switch
            ))
            self._last_verification_sample["remote_ems"] = remote.state if remote else None
            if remote is None or remote.state != "off":
                good = 0
                self._last_verification_sample.update(
                    samples=0, rejection_reason="remote_ems_not_off",
                    rejection_reasons=["remote_ems_not_off"], qualifying=False,
                    work_mode=None, battery_freshness=None, grid_freshness=None,
                    battery_kw=None, grid_import_kw=None, source_at=None, age_seconds=None,
                    grid_source_at=None, grid_age_seconds=None, charging=None, importing=None,
                )
                observe(samples_before, ["remote_ems_not_off"])
                await self._sleep(0.2)
                continue
            physical = await self._verification_read("physical", self._read_physical())
            self._last_verification_sample["power_observed_this_iteration"] = True
            if first_physical_read:
                self._event("local_first_read", **self._power_evidence(physical))
                first_physical_read = False
            self._last_verification_sample.update(self._power_evidence(physical))
            work_mode = await self._verification_read(
                "work_mode", self._ha.get_state(ENTITY_EMS_MODE)
            )
            # Local Maximum Self Consumption is not idle: overnight the battery covers
            # house load (~0.3-0.5 kW here), which is above the Standby deadband. That is
            # restored local behaviour. Continued grid-import charging is not.
            charging = (
                physical.battery_power_kw is not None
                and physical.battery_power_kw > band
            )
            importing = (
                physical.grid_import_kw is not None and physical.grid_import_kw > band
            )
            battery = self._power_predicate(
                physical.battery_power_kw, physical.battery_power_updated_at, requested_at,
            )
            grid = self._power_predicate(
                physical.grid_import_kw, physical.grid_import_updated_at, requested_at,
            )
            rejections = [f"{channel}:{predicate['rejection_reason']}"
                          for channel, predicate in (("battery", battery), ("grid", grid))
                          if predicate["rejection_reason"] is not None]
            if charging and importing:
                rejections.append("charging_with_grid_import")
            if work_mode is None or work_mode.state != "Maximum Self Consumption":
                rejections.append("work_mode_not_msc")
            if not rejections:
                if physical.battery_power_updated_at != previous_source:
                    good += 1
                    previous_source = physical.battery_power_updated_at
            else:
                good = 0
            self._last_verification_sample.update(
                samples=good, remote_ems=remote.state if remote else None,
                work_mode=work_mode.state if work_mode else None,
                battery_freshness=battery, grid_freshness=grid,
                charging=charging, importing=importing, rejection_reasons=rejections,
                qualifying=not rejections,
                rejection_reason=(rejections[0] if rejections else
                                  None if good >= _STABLE_GOOD_SAMPLES else
                                   "awaiting_distinct_samples"),
                last_counted_source_at=previous_source.isoformat() if previous_source else None,
            )
            observe(samples_before, rejections)
            if good >= _STABLE_GOOD_SAMPLES:
                self._event("local_power_verified", **self._last_verification_sample)
                return True
            await self._sleep(0.2)
        self._last_verification_sample.update(
            verification_elapsed_ms=(time.perf_counter() - verification_started) * 1000,
            deadline_remaining_seconds=0.0,
        )
        self._event("local_power_timeout", samples=good,
                    last_sample=self._last_verification_sample)
        return False

    async def _verify_charge_command(
        self,
        intent: BatteryControlIntent,
        *,
        min_kw: float,
        commanded_mode: str,
        commanded_charge_limit_kw: float,
        command_started_at: dt.datetime,
        cancel_event: asyncio.Event | None,
    ) -> tuple[bool, str | None]:
        return await self._verify_command_response(
            lambda physical: self._reject_charge_sample(
                physical,
                intent,
                min_kw=min_kw,
                commanded_mode=commanded_mode,
                commanded_charge_limit_kw=commanded_charge_limit_kw,
                command_started_at=command_started_at,
            ),
            requested_at=command_started_at, cancel_event=cancel_event,
            commanded_kw=commanded_charge_limit_kw, min_kw=min_kw,
        )

    async def _verify_command_response(
        self, reject: Callable[[PhysicalSnapshot], str | None], *,
        requested_at: dt.datetime, cancel_event: asyncio.Event | None,
        commanded_kw: float, min_kw: float,
    ) -> tuple[bool, str | None]:
        """Bound settling and require three distinct post-write battery reports."""
        timeout = self._settings.battery_control_physical_verify_timeout_seconds
        deadline = self._monotonic() + timeout
        good = 0
        previous_source: dt.datetime | None = None
        previous_observation: tuple[object, ...] | None = None
        emitted = 0
        last_reason: str | None = "no_physical_response"
        pending_read = False
        self._command_verification = {
            "attempt_id": self._attempt_id,
            "requested_at": requested_at.isoformat(), "commanded_kw": commanded_kw,
            "min_kw": max(min_kw, self._settings.battery_control_deadband_kw),
            "required_samples": _STABLE_GOOD_SAMPLES, "samples": 0, "verified": False,
        }
        self._event("command_verification_start", **self._command_verification)
        try:
            async with asyncio.timeout(timeout):
                while self._monotonic() < deadline:
                    if cancel_event is not None and cancel_event.is_set():
                        last_reason = "cancelled"
                        break
                    pending_read = True
                    physical = await self._read_physical()
                    pending_read = False
                    reason = reject(physical)
                    source = physical.battery_power_updated_at
                    counted = reason is None and source is not None and (
                        previous_source is None or source > previous_source
                    )
                    if reason is not None:
                        good = 0
                    elif counted:
                        good += 1
                        previous_source = source
                    last_reason = reason or (
                        None if good >= _STABLE_GOOD_SAMPLES else "awaiting_distinct_samples"
                    )
                    self._command_verification.update(
                        self._power_evidence(physical), samples=good, sample_counted=counted,
                        rejection_reason=last_reason, last_sample_rejection=reason,
                        verified=good >= _STABLE_GOOD_SAMPLES,
                    )
                    signature = (source, physical.ems_mode, reason, good)
                    if signature != previous_observation and emitted < 256:
                        self._event("command_observation", **self._command_verification)
                        emitted += 1
                        previous_observation = signature
                    if good >= _STABLE_GOOD_SAMPLES:
                        self._event("command_power_verified", **self._command_verification)
                        return True, None
                    await self._sleep(0.2)
        except TimeoutError:
            # A deadline during observation sleep is not a failed HA read. Retain
            # the physical rejection and identify the phase that exhausted time.
            if pending_read:
                last_reason = "command_read_deadline_expired"
        self._command_verification.update(
            rejection_reason=last_reason,
            deadline_phase="read" if pending_read else "observation",
        )
        self._event("command_power_timeout", **self._command_verification)
        return False, last_reason

    def _reject_charge_sample(
        self,
        physical: PhysicalSnapshot,
        intent: BatteryControlIntent,
        *,
        min_kw: float,
        commanded_mode: str,
        commanded_charge_limit_kw: float,
        command_started_at: dt.datetime,
    ) -> str | None:
        s = self._settings
        deadband = s.battery_control_deadband_kw

        if physical.battery_power_kw is None:
            return "battery_power_missing"
        if physical.grid_import_kw is None or physical.grid_export_kw is None:
            return "grid_power_missing"
        if physical.soc_pct is None:
            return "soc_missing"
        if physical.ems_mode is None:
            return "ems_mode_missing"

        if any(not math.isfinite(value) for value in (
            physical.battery_power_kw, physical.grid_import_kw,
            physical.grid_export_kw, physical.soc_pct,
        )):
            return "command_telemetry_invalid"

        charge_cutoff = intent.cutoff_soc_pct - s.battery_control_charge_cutoff_margin_pct
        stale = self._reject_stale_sample(
            physical,
            command_started_at,
            soc_headroom_pct=charge_cutoff - physical.soc_pct,
        )
        if stale is not None:
            return stale

        if physical.ems_mode != commanded_mode:
            return "wrong_ems_mode"
        if physical.battery_power_kw < max(min_kw, deadband):
            return "battery_charge_below_min"
        if physical.grid_export_kw > deadband:
            return "charge_with_export_contradiction"
        from .charge_strategy import charge_observation_reason

        if not self._headroom_telemetry_fresh(physical):
            return "charge_sources_stale_or_missing"
        assert physical.load_power_kw is not None and physical.pv_power_kw is not None
        source_reason = charge_observation_reason(
            settings=s, requested_kw=commanded_charge_limit_kw,
            battery_kw=physical.battery_power_kw, load_kw=physical.load_power_kw,
            pv_kw=physical.pv_power_kw, grid_import_kw=physical.grid_import_kw,
            grid_export_kw=physical.grid_export_kw,
            site_limit_kw=self._require_capabilities().grid_import_limit_kw,
        )
        if source_reason not in {None, "solar_now_sufficient"}:
            return source_reason
        if intent.expected_grid_direction == "import" and source_reason != "solar_now_sufficient":
            if (physical.grid_import_kw < s.battery_control_min_actionable_meter_effect_kw
                    and intent.grid_charge):
                return "expected_import_missing"
            if (
                intent.expected_grid_kw_min is not None
                and physical.grid_import_kw + 1e-9 < intent.expected_grid_kw_min
            ):
                return "grid_import_below_expected"
            if (
                intent.expected_grid_kw_max is not None
                and physical.grid_import_kw - 1e-9 > intent.expected_grid_kw_max
            ):
                return "grid_import_above_expected"
        capabilities = self._require_capabilities()
        if physical.grid_import_kw > capabilities.grid_import_limit_kw + 1e-9:
            return "site_import_exceeded"
        if physical.grid_export_kw > capabilities.grid_export_limit_kw + 1e-9:
            return "unexpected_export"
        if not intent.export and physical.grid_export_kw > deadband:
            return "unplanned_export"
        if physical.soc_pct >= charge_cutoff:
            return "soc_cutoff_breached"
        # Ignore HA displayed 0.0 (known number-register defect); a real non-zero
        # mismatch still fails closed.
        if (
            physical.charge_limit_kw is not None
            and abs(physical.charge_limit_kw) > 0.05
            and abs(physical.charge_limit_kw - commanded_charge_limit_kw) > 0.05
        ):
            return "charge_limit_mismatch"
        return source_reason

    async def _verify_discharge_command(
        self,
        intent: BatteryControlIntent,
        *,
        min_kw: float,
        commanded_mode: str,
        commanded_discharge_limit_kw: float,
        soc_floor_pct: float,
        command_started_at: dt.datetime,
        cancel_event: asyncio.Event | None,
    ) -> tuple[bool, str | None]:
        return await self._verify_command_response(
            lambda physical: self._reject_discharge_sample(
                physical,
                intent,
                min_kw=min_kw,
                commanded_mode=commanded_mode,
                commanded_discharge_limit_kw=commanded_discharge_limit_kw,
                soc_floor_pct=soc_floor_pct,
                command_started_at=command_started_at,
            ),
            requested_at=command_started_at, cancel_event=cancel_event,
            commanded_kw=commanded_discharge_limit_kw, min_kw=min_kw,
        )

    def _reject_discharge_sample(
        self,
        physical: PhysicalSnapshot,
        intent: BatteryControlIntent,
        *,
        min_kw: float,
        commanded_mode: str,
        commanded_discharge_limit_kw: float,
        soc_floor_pct: float,
        command_started_at: dt.datetime,
    ) -> str | None:
        s = self._settings
        deadband = s.battery_control_deadband_kw

        if physical.battery_power_kw is None:
            return "battery_power_missing"
        if physical.grid_import_kw is None or physical.grid_export_kw is None:
            return "grid_power_missing"
        if physical.soc_pct is None:
            return "soc_missing"
        if physical.ems_mode is None:
            return "ems_mode_missing"

        if any(not math.isfinite(value) for value in (
            physical.battery_power_kw, physical.grid_import_kw,
            physical.grid_export_kw, physical.soc_pct,
        )):
            return "command_telemetry_invalid"

        discharge_floor = soc_floor_pct + s.battery_control_discharge_cutoff_margin_pct
        stale = self._reject_stale_sample(
            physical,
            command_started_at,
            soc_headroom_pct=physical.soc_pct - discharge_floor,
        )
        if stale is not None:
            return stale

        if physical.ems_mode != commanded_mode:
            return "wrong_ems_mode"
        # Sigenergy reports battery power negative while discharging.
        if -physical.battery_power_kw < max(min_kw, deadband):
            return "battery_discharge_below_min"
        if physical.soc_pct <= discharge_floor:
            return "soc_floor_breached"

        if intent.export:
            if (
                intent.expected_grid_kw_min is not None
                and physical.grid_export_kw + 1e-9 < intent.expected_grid_kw_min
            ):
                return "grid_export_below_expected"
            if (
                intent.expected_grid_kw_max is not None
                and physical.grid_export_kw - 1e-9 > intent.expected_grid_kw_max
            ):
                return "grid_export_above_expected"
            if physical.grid_export_kw > deadband and physical.grid_import_kw > deadband:
                return "export_with_import_contradiction"
        elif physical.grid_export_kw > deadband:
            return "unplanned_export"

        capabilities = self._require_capabilities()
        if physical.grid_export_kw > capabilities.grid_export_limit_kw + 1e-9:
            return "site_export_exceeded"
        if physical.grid_import_kw > capabilities.grid_import_limit_kw + 1e-9:
            return "site_import_exceeded"
        # Ignore HA displayed 0.0 (known number-register defect); a real non-zero
        # mismatch still fails closed.
        if (
            physical.discharge_limit_kw is not None
            and abs(physical.discharge_limit_kw) > 0.05
            and abs(physical.discharge_limit_kw - commanded_discharge_limit_kw) > 0.05
        ):
            return "discharge_limit_mismatch"
        return None

    def _reject_stale_sample(
        self,
        physical: PhysicalSnapshot,
        command_started_at: dt.datetime,
        *,
        soc_headroom_pct: float,
    ) -> str | None:
        deadband = self._settings.battery_control_deadband_kw
        # Native last_reported advances even for unchanged values. Pre-write battery
        # power cannot prove a new setpoint took effect (especially a step down).
        reference = physical.sampled_at or dt.datetime.now(dt.UTC)
        for label, updated in (
            ("battery_power", physical.battery_power_updated_at),
            ("grid_import", physical.grid_import_updated_at),
            ("grid_export", physical.grid_export_updated_at),
        ):
            if updated is None:
                return f"stale_timestamp_missing:{label}"
            age = (reference - updated).total_seconds()
            if age < 0:
                return f"source_timestamp_future:{label}"
            # An unchanged zero on the unused grid direction may stop reporting.
            # Battery power and nonzero grid flow still need fresh post-write evidence.
            if (
                label == "grid_export"
                and physical.grid_export_kw is not None
                and physical.grid_export_kw <= deadband
            ) or (
                label == "grid_import"
                and physical.grid_import_kw is not None
                and physical.grid_import_kw <= deadband
            ):
                continue
            if age > self._settings.battery_control_max_telemetry_age_seconds:
                return f"stale_source:{label}"
            if updated < command_started_at:
                return f"stale_pre_command:{label}"

        # SoC only emits on a 0.1% change, which is far slower than the verification
        # deadline, so requiring it to tick post-command would reject sound commands. It
        # guards the discharge floor rather than proving the command took effect, and over
        # this bound it drifts well inside the cut-off margin.
        if physical.soc_updated_at is None:
            return "stale_timestamp_missing:soc"
        reference = physical.sampled_at or command_started_at
        if (
            reference - physical.soc_updated_at
        ).total_seconds() > self._settings.battery_control_max_soc_age_seconds:
            # A pinned SoC stops emitting altogether, so age cannot tell "full and
            # steady" from "feed dead" — a battery at 100% goes over this bound within
            # the hour and then failed every cycle of the 2026-08-19 export. Reaching
            # here already proves battery power ticked post-command, so the integration
            # is live and the reading is pinned. What age costs is confidence in the
            # cut-off this signal guards, so accept it only well clear of that limit.
            if soc_headroom_pct < self._settings.battery_control_stale_soc_headroom_pct:
                return "stale_soc"
        return None

    async def _read_physical(self) -> PhysicalSnapshot:
        if self._physical is not None:
            return await self._physical.read_physical()
        entity_ids = [
            ENTITY_BATTERY_POWER,
            ENTITY_CONSUMED_POWER,
            ENTITY_GRID_IMPORT_POWER,
            ENTITY_GRID_EXPORT_POWER,
            ENTITY_SOC,
            ENTITY_PV_POWER,
            self.mode_select,
            self._settings.battery_control_charge_limit_entity,
            self._settings.battery_control_discharge_limit_entity,
            self._settings.battery_control_charge_cutoff_entity,
            self._settings.battery_control_discharge_cutoff_entity,
        ]
        states = await self._ha.get_states(entity_ids)
        batt = states.get(ENTITY_BATTERY_POWER)
        load = states.get(ENTITY_CONSUMED_POWER)
        grid_in = states.get(ENTITY_GRID_IMPORT_POWER)
        grid_out = states.get(ENTITY_GRID_EXPORT_POWER)
        soc = states.get(ENTITY_SOC)
        pv = states.get(ENTITY_PV_POWER)
        mode = states.get(self.mode_select)
        charge_lim = states.get(self._settings.battery_control_charge_limit_entity)
        discharge_lim = states.get(self._settings.battery_control_discharge_limit_entity)
        charge_cut = states.get(self._settings.battery_control_charge_cutoff_entity)
        discharge_cut = states.get(self._settings.battery_control_discharge_cutoff_entity)
        now = dt.datetime.now(tz=dt.UTC)
        return PhysicalSnapshot(
            battery_power_kw=batt.as_float() if batt else None,
            load_power_kw=load.as_float() if load else None,
            grid_import_kw=grid_in.as_float() if grid_in else None,
            grid_export_kw=grid_out.as_float() if grid_out else None,
            soc_pct=soc.as_float() if soc else None,
            ems_mode=mode.state if mode else None,
            pv_power_kw=pv.as_float() if pv else None,
            load_power_updated_at=(load.last_reported or load.last_updated) if load else None,
            pv_power_updated_at=(pv.last_reported or pv.last_updated) if pv else None,
            sampled_at=now,
            battery_power_updated_at=(batt.last_reported or batt.last_updated) if batt else None,
            grid_import_updated_at=(
                (grid_in.last_reported or grid_in.last_updated) if grid_in else None
            ),
            grid_export_updated_at=(
                (grid_out.last_reported or grid_out.last_updated) if grid_out else None
            ),
            soc_updated_at=(soc.last_reported or soc.last_updated) if soc else None,
            charge_limit_kw=charge_lim.as_float() if charge_lim else None,
            discharge_limit_kw=discharge_lim.as_float() if discharge_lim else None,
            charge_cutoff_pct=charge_cut.as_float() if charge_cut else None,
            discharge_cutoff_pct=discharge_cut.as_float() if discharge_cut else None,
            ems_mode_updated_at=(mode.last_reported or mode.last_updated) if mode else None,
        )

    def _headroom_telemetry_fresh(self, physical: PhysicalSnapshot) -> bool:
        now = dt.datetime.now(tz=dt.UTC)

        def fresh(value: float | None, updated_at: dt.datetime | None) -> bool:
            return bool(
                value is not None
                and math.isfinite(value)
                and value >= 0.0
                and updated_at is not None
                and 0.0 <= (now - updated_at).total_seconds()
                <= self._settings.battery_control_max_telemetry_age_seconds
            )

        # Sigen stops reporting PV after it reaches zero at sunset. A fresh load
        # report proves the integration is live, so pinned zero PV remains valid.
        return fresh(physical.load_power_kw, physical.load_power_updated_at) and (
            physical.pv_power_kw is not None
            and math.isfinite(physical.pv_power_kw)
            and physical.pv_power_kw >= 0.0
            and (
                abs(physical.pv_power_kw) < 1e-9
                or fresh(physical.pv_power_kw, physical.pv_power_updated_at)
            )
        )

    def _require_capabilities(self) -> EffectiveCapabilities:
        if self._capabilities is None:
            raise ValueError("effective capabilities are required for economic commands")
        return self._capabilities

    async def _tracked_select(
        self, entity_id: str, option: str, *, cancel_event: asyncio.Event | None
    ) -> AckResult:
        self._event("select_request", entity_id=entity_id, option=option)
        self._service_calls.append(
            ("select", "select_option", {"entity_id": entity_id, "option": option})
        )
        ack = await self._ha.select_option(
            entity_id,
            option,
            timeout_s=self._settings.battery_control_command_timeout_seconds,
            poll_interval_s=self._settings.battery_control_command_poll_seconds,
            cancel_event=cancel_event,
        )
        self._ack_results.append(ack)
        self._event("select_ack", entity_id=entity_id, status=ack.status.value,
                    latency_ms=ack.latency_ms)
        return ack

    async def _tracked_switch(
        self, entity_id: str, on: bool, *, cancel_event: asyncio.Event | None
    ) -> AckResult:
        service = "turn_on" if on else "turn_off"
        self._event("switch_request", entity_id=entity_id, on=on)
        self._service_calls.append(("switch", service, {"entity_id": entity_id}))
        ack = await self._ha.turn_switch(
            entity_id,
            on,
            timeout_s=self._settings.battery_control_command_timeout_seconds,
            poll_interval_s=self._settings.battery_control_command_poll_seconds,
            cancel_event=cancel_event,
        )
        self._ack_results.append(ack)
        self._event("switch_ack", entity_id=entity_id, status=ack.status.value,
                    latency_ms=ack.latency_ms)
        return ack

    async def _tracked_number(
        self, entity_id: str, value: float, *, cancel_event: asyncio.Event | None
    ) -> AckResult:
        self._event("limit_request", entity_id=entity_id, value=value)
        self._service_calls.append(
            ("number", "set_value", {"entity_id": entity_id, "value": value})
        )
        ack = await self._ha.set_number(
            entity_id,
            value,
            timeout_s=self._settings.battery_control_command_timeout_seconds,
            poll_interval_s=self._settings.battery_control_command_poll_seconds,
            cancel_event=cancel_event,
        )
        self._ack_results.append(ack)
        self._event("limit_ack", entity_id=entity_id, status=ack.status.value,
                    latency_ms=ack.latency_ms)
        return ack

    def _fallback_incomplete(
        self,
        command_id: str,
        reason: str,
        incomplete_code: str,
        t0: float,
        evidence: dict[str, object],
        *,
        lockout: bool,
    ) -> SigenergyControlResult:
        self._consecutive_failures += 1
        lockout = lockout or self._consecutive_failures > self._settings.battery_control_retry_limit
        return SigenergyControlResult(
            control=ControlResult(
                command_id=command_id,
                requested_state=ControllerState.FALLBACK,
                observed_state=ControllerState.LOCKOUT if lockout else ControllerState.FALLBACK,
                entity_readback={
                    "fallback_verified": "false",
                    "incomplete": incomplete_code,
                    "standby_ack": str(evidence.get("standby_ack")),
                    "neutral_ok": str(evidence.get("neutral_ok")),
                    "remote_off_ack": str(evidence.get("remote_off_ack")),
                    "local_behavior_ok": str(evidence.get("local_behavior_ok")),
                },
                physical_verified=False,
                retries=self._consecutive_failures,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                failure_reason=incomplete_code,
                lockout_reason=incomplete_code if lockout else None,
            ),
            service_calls=list(self._service_calls),
            ack_results=list(self._ack_results),
            lockout=lockout,
            phase_timings_ms=dict(self._phase_timings_ms),
        )

    async def _failure_fallback(
        self,
        command_id: str,
        reason: str,
        t0: float,
        cancel_event: asyncio.Event | None,
        *, verify_charge_ceiling: bool = False,
    ) -> SigenergyControlResult:
        self._consecutive_failures += 1
        command_timings = dict(self._phase_timings_ms)
        command_verification = dict(self._command_verification)
        result = await self.fallback(reason, command_id=command_id, cancel_event=cancel_event,
                                     verify_charge_ceiling=verify_charge_ceiling)
        result.phase_timings_ms = {**command_timings, **result.phase_timings_ms}
        result.trigger_failure_reason = reason
        result.verification.update(
            command_verified=False, command=command_verification,
            recovery_verified=result.control.physical_verified,
        )
        if self._consecutive_failures > self._settings.battery_control_retry_limit:
            result.lockout = True
            result.control = ControlResult(
                command_id=result.control.command_id,
                requested_state=ControllerState.FALLBACK,
                observed_state=ControllerState.LOCKOUT,
                entity_readback=result.control.entity_readback,
                physical_verified=result.control.physical_verified,
                retries=self._consecutive_failures,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                failure_reason=reason,
                lockout_reason=reason,
            )
        return result

    def _fail(
        self,
        command_id: str,
        state: ControllerState,
        reason: str,
        t0: float,
        *,
        lockout: bool = False,
    ) -> SigenergyControlResult:
        return SigenergyControlResult(
            control=ControlResult(
                command_id=command_id,
                requested_state=state,
                observed_state=ControllerState.LOCKOUT if lockout else state,
                entity_readback={},
                physical_verified=False,
                retries=0,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                failure_reason=reason,
                lockout_reason=reason if lockout else None,
            ),
            service_calls=list(self._service_calls),
            ack_results=list(self._ack_results),
            lockout=lockout,
            phase_timings_ms=dict(self._phase_timings_ms),
        )


def _configured_capabilities(settings: Settings) -> EffectiveCapabilities | None:
    resolution = resolve_capabilities(
        None,
        battery_capacity_kwh=settings.battery_capacity_kwh,
        battery_max_charge_kw=settings.battery_max_charge_kw,
        battery_max_discharge_kw=settings.battery_max_discharge_kw,
        inverter_ac_limit_kw=settings.inverter_limit_kw,
        site_import_limit_kw=settings.site_import_limit_kw,
        site_export_limit_kw=settings.site_export_limit_kw,
        export_operating_margin_pct=settings.export_operating_margin_pct,
    )
    return resolution.effective
