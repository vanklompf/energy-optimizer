"""Battery-control loop: lease, authorize, actuate, fallback, heartbeat.

Extracted from Service so orchestration stays thin. Methods are mixed into Service.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import uuid
from dataclasses import dataclass

from sqlalchemy import select

from .config import Settings
from .ha_client import HaClient
from .mqtt_publish import MqttPublisher
from .safety import (
    BaselineSample,
    SafetyInputs,
    SafetyReport,
    evaluate,
    evaluate_reentry_baseline,
)
from .store import EvTelemetry, Forecast, PlanStep, Price, Run, Store, Telemetry, utcnow
from .watchdog import watchdog_health_from_ha

logger = logging.getLogger(__name__)

# Operator override of the planner's chosen direction, for testing a direction on demand
# or forcing one by hand. The request lives in process memory and expires on its own so a
# forgotten arm cannot outlive its intent or survive a restart.
_MANUAL_COMMAND_DEFAULT_DURATION_SECONDS = 300.0
_MANUAL_COMMAND_MAX_DURATION_SECONDS = 1800.0
_MANUAL_COMMAND_DIRECTIONS = ("CHARGE", "DISCHARGE", "EXPORT")
_MANUAL_COMMAND_REASON_CODES = {
    "CHARGE": ("manual_grid_charge_test",),
    "DISCHARGE": ("manual_discharge_test",),
    "EXPORT": ("manual_export_test",),
}

# Back-compat aliases for callers still using the charge-only names.
_MANUAL_CHARGE_DEFAULT_DURATION_SECONDS = _MANUAL_COMMAND_DEFAULT_DURATION_SECONDS
_MANUAL_CHARGE_MAX_DURATION_SECONDS = _MANUAL_COMMAND_MAX_DURATION_SECONDS


@dataclass(frozen=True, slots=True)
class ManualCommandRequest:
    """One operator-requested battery command the control loop prefers over the plan.

    ``direction`` is one of ``CHARGE``, ``DISCHARGE`` (to house load), or ``EXPORT``
    (discharge to grid). It only selects *what* the loop commands; every gate, blocker,
    ramp limit, and physical verification still applies.
    """

    request_id: str
    direction: str
    target_kw: float
    requested_at: dt.datetime
    expires_at: dt.datetime
    reason_codes: tuple[str, ...] = ()
    completion_policy: str = "return_to_planner"
    primary_failure_reason: str | None = None
    baseline: dict[str, object] | None = None


# Back-compat alias; older references may still import the charge-only name.
ManualChargeRequest = ManualCommandRequest


class BatteryMixin:
    """Battery actuation loop. Concrete Service supplies settings/store/MQTT."""

    settings: Settings
    store: Store
    controller_owner_id: str
    _battery_control_lock: asyncio.Lock
    _mqtt: MqttPublisher | None
    _manual_command: ManualCommandRequest | None

    def _latest_soc_with_age(self, now: dt.datetime) -> tuple[float | None, float | None]:
        raise NotImplementedError

    def _latest_ev_telemetry(self) -> EvTelemetry | None:
        raise NotImplementedError

    def _telemetry_stale(self, now: dt.datetime) -> tuple[bool, list[str]]:
        raise NotImplementedError

    def _future_prices(self, now: dt.datetime) -> list[Price]:
        raise NotImplementedError

    def _have_current_price(self, prices: list[Price], now: dt.datetime) -> bool:
        raise NotImplementedError

    def _known_price_hours(self, prices: list[Price], now: dt.datetime) -> float:
        raise NotImplementedError

    # --- manual command override (charge / discharge / export) -------------
    def request_manual_command(
        self,
        *,
        direction: str,
        target_kw: float,
        duration_seconds: float | None = None,
        now: dt.datetime | None = None,
        request_id: str | None = None,
        reason_codes: tuple[str, ...] = (),
        completion_policy: str = "return_to_planner",
        primary_failure_reason: str | None = None,
        baseline: dict[str, object] | None = None,
    ) -> ManualCommandRequest:
        """Arm one bounded battery command, overriding the direction the plan chose.

        ``direction`` is ``CHARGE``, ``DISCHARGE`` (to house load), or ``EXPORT`` (to
        grid). The planner only chooses a direction when the price spread justifies it,
        so this exists to drive one on demand. It does not bypass any gate: mode,
        ``battery_control_enabled``, the per-direction gate, authorization blockers, the
        ramp limit, and physical verification all still apply.
        """
        now = now or utcnow()
        direction, duration = self._validate_manual_command(
            direction=direction,
            target_kw=target_kw,
            duration_seconds=duration_seconds,
        )

        request = ManualCommandRequest(
            request_id=request_id or str(uuid.uuid4()),
            direction=direction,
            target_kw=float(target_kw),
            requested_at=now,
            expires_at=now + dt.timedelta(seconds=duration),
            reason_codes=reason_codes,
            completion_policy=completion_policy,
            primary_failure_reason=primary_failure_reason,
            baseline=baseline,
        )
        self._manual_command = request
        logger.warning(
            "manual %s command armed: %.2f kW until %s (request %s)",
            request.direction,
            request.target_kw,
            request.expires_at.isoformat(),
            request.request_id,
        )
        return request

    def _validate_manual_command(
        self,
        *,
        direction: str,
        target_kw: float,
        duration_seconds: float | None,
    ) -> tuple[str, float]:
        s = self.settings
        direction = direction.strip().upper()
        if direction not in _MANUAL_COMMAND_DIRECTIONS:
            raise ValueError(
                f"direction must be one of {_MANUAL_COMMAND_DIRECTIONS}"
            )
        duration = (
            _MANUAL_COMMAND_DEFAULT_DURATION_SECONDS
            if duration_seconds is None
            else float(duration_seconds)
        )

        # Refuse arming against a closed gate: otherwise every control cycle would fail
        # the intent and fall back. Mirror exactly the gates the intent builder enforces.
        if direction == "CHARGE":
            if not s.battery_control_grid_charge_enabled:
                raise ValueError("battery_control_grid_charge_enabled is false")
            max_kw = s.battery_control_max_charge_kw
            max_name = "battery_control_max_charge_kw"
        else:
            if not s.battery_control_authorize_discharge:
                raise ValueError("battery_control_authorize_discharge is false")
            if "DISCHARGE" not in s.battery_control_supported_directions:
                raise ValueError("DISCHARGE not in battery_control_supported_directions")
            if direction == "EXPORT" and not s.battery_export_enabled:
                raise ValueError("battery_export_enabled is false")
            max_kw = s.battery_control_max_discharge_kw
            max_name = "battery_control_max_discharge_kw"

        if target_kw < s.battery_control_deadband_kw:
            raise ValueError(
                f"target_kw must be at least the deadband {s.battery_control_deadband_kw} kW"
            )
        if target_kw > max_kw + 1e-9:
            raise ValueError(f"target_kw exceeds {max_name} ({max_kw} kW)")
        if duration <= 0 or duration > _MANUAL_COMMAND_MAX_DURATION_SECONDS:
            raise ValueError(
                f"duration_seconds must be within 0-{_MANUAL_COMMAND_MAX_DURATION_SECONDS:.0f}"
            )

        return direction, duration

    def request_manual_charge(
        self,
        *,
        target_kw: float,
        duration_seconds: float | None = None,
        now: dt.datetime | None = None,
    ) -> ManualCommandRequest:
        """Charge-only alias for :meth:`request_manual_command` (checkpoint 1)."""
        return self.request_manual_command(
            direction="CHARGE",
            target_kw=target_kw,
            duration_seconds=duration_seconds,
            now=now,
        )

    async def request_manual_command_serialized(
        self,
        *,
        direction: str,
        target_kw: float,
        duration_seconds: float | None = None,
        now: dt.datetime | None = None,
    ) -> ManualCommandRequest:
        """Serialize API-originated manual commands with control and re-entry."""
        now = now or utcnow()
        async with self._battery_control_lock:
            active = self.active_manual_command(now)
            if active is not None:
                raise ValueError("a manual command is already armed")
            return self.request_manual_command(
                direction=direction,
                target_kw=target_kw,
                duration_seconds=duration_seconds,
                now=now,
            )

    async def clear_manual_command_serialized(self) -> None:
        async with self._battery_control_lock:
            if (
                self._manual_command is not None
                and self._manual_command.completion_policy
                == "verified_fallback_then_hold_lockout"
            ):
                raise ValueError("supervised re-entry must complete its verified fallback")
            self.clear_manual_command()

    async def clear_control_lockout_serialized(
        self, *, now: dt.datetime
    ) -> tuple[str, bool]:
        from .control_store import clear_lockout

        async with self._battery_control_lock:
            if (
                self._manual_command is not None
                and self._manual_command.completion_policy
                == "verified_fallback_then_hold_lockout"
            ):
                raise ValueError("cannot clear lockout during supervised re-entry")
            with self.store.session() as session:
                state = clear_lockout(session, now=now)
                return state.state, False

    def clear_manual_command(self) -> None:
        """Drop any armed request; the next control cycle returns to the plan."""
        if self._manual_command is not None:
            logger.warning("manual command cleared: %s", self._manual_command.request_id)
        self._manual_command = None

    def clear_manual_charge(self) -> None:
        """Back-compat alias for :meth:`clear_manual_command`."""
        self.clear_manual_command()

    def active_manual_command(self, now: dt.datetime) -> ManualCommandRequest | None:
        request = self._manual_command
        if request is None:
            return None
        if now >= request.expires_at:
            logger.info("manual command expired: %s", request.request_id)
            self._manual_command = None
            return None
        return request

    def active_manual_charge(self, now: dt.datetime) -> ManualCommandRequest | None:
        """Back-compat alias for :meth:`active_manual_command`."""
        return self.active_manual_command(now)

    def manual_command_ramp_seconds(self, target_kw: float) -> float:
        """Cycles the 0.5 kW/step ramp needs to reach the target from a standstill."""
        s = self.settings
        if s.battery_control_max_power_step_kw <= 0:
            return 0.0
        steps = math.ceil(target_kw / s.battery_control_max_power_step_kw)
        return max(0, steps - 1) * s.battery_control_cadence_seconds

    def manual_charge_ramp_seconds(self, target_kw: float) -> float:
        """Back-compat alias for :meth:`manual_command_ramp_seconds`."""
        return self.manual_command_ramp_seconds(target_kw)

    def manual_command_status(self, now: dt.datetime | None = None) -> dict[str, object] | None:
        now = now or utcnow()
        request = self.active_manual_command(now)
        if request is None:
            return None
        return {
            "request_id": request.request_id,
            "direction": request.direction,
            "target_kw": request.target_kw,
            "requested_at": request.requested_at.isoformat(),
            "expires_at": request.expires_at.isoformat(),
            "seconds_remaining": max(0.0, (request.expires_at - now).total_seconds()),
            "ramp_estimate_seconds": self.manual_command_ramp_seconds(request.target_kw),
            "completion_policy": request.completion_policy,
            "reason_codes": list(request.reason_codes),
        }

    def supervised_reentry_status(self) -> dict[str, object] | None:
        with self.store.session() as session:
            from .control_store import ensure_controller_state

            raw = ensure_controller_state(session).armed_reason
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return (
            value
            if isinstance(value, dict) and value.get("kind") == "supervised_reentry"
            else None
        )

    def _persist_reentry_status(self, status: dict[str, object]) -> None:
        from .control_store import ensure_controller_state

        with self.store.session() as session:
            ensure_controller_state(session).armed_reason = json.dumps(status, sort_keys=True)

    async def _collect_reentry_baseline(self) -> list[BaselineSample]:
        """Collect a 30-second local-EMS window while battery control is serialized."""
        s = self.settings
        if not s.ha_token:
            raise ValueError("Home Assistant token is not configured")
        samples: list[BaselineSample] = []
        async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
            for index in range(7):
                snap = await ha.snapshot()
                samples.append(
                    BaselineSample(
                        ts=snap.ts,
                        soc_pct=snap.soc_pct,
                        battery_kw=(snap.batt_charge_kw or 0.0)
                        - (snap.batt_discharge_kw or 0.0),
                        pv_kw=snap.pv_kw,
                        load_kw=snap.load_kw,
                        grid_import_kw=snap.grid_import_kw,
                        grid_export_kw=snap.grid_export_kw,
                        ems_mode=snap.ems_mode,
                        stale=snap.stale,
                    )
                )
                if index < 6:
                    await asyncio.sleep(5)
        return samples

    async def request_supervised_reentry(
        self,
        *,
        direction: str,
        target_kw: float,
        duration_seconds: float,
        now: dt.datetime | None = None,
    ) -> dict[str, object]:
        """Atomically evaluate local state and arm the sole lockout bypass."""
        from .control_store import (
            ensure_controller_state,
            finalize_action,
            is_locked_out,
            persist_pending_action,
            set_supervised_reentry_active,
        )

        now = now or utcnow()
        direction, duration_seconds = self._validate_manual_command(
            direction=direction,
            target_kw=target_kw,
            duration_seconds=duration_seconds,
        )
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                raise ValueError("controller lease is held by another owner")
            stop_renewal, _lease_lost, renewal_task = lease
            try:
                with self.store.session() as session:
                    if not is_locked_out(session, now=now):
                        raise ValueError("an active lockout is required")
                    primary_failure = ensure_controller_state(session).lockout_reason
                if self._manual_command is not None:
                    raise ValueError("a manual command is already armed")

                request_id = str(uuid.uuid4())
                samples = await self._collect_reentry_baseline()
                report = evaluate_reentry_baseline(
                    samples,
                    direction=direction,
                    target_kw=target_kw,
                    min_soc_pct=self.settings.battery_control_min_soc_pct,
                    max_soc_pct=self.settings.battery_control_max_soc_pct,
                    max_grid_import_kw=self.settings.battery_control_max_grid_import_kw,
                    max_grid_export_kw=self.settings.battery_control_max_grid_export_kw,
                    battery_capacity_kwh=self.settings.battery_capacity_kwh,
                    duration_seconds=duration_seconds,
                )
                baseline = report.as_dict()
                baseline_command_id = str(uuid.uuid4())
                with self.store.session() as session:
                    persist_pending_action(
                        session,
                        command_id=baseline_command_id,
                        source_run_id=None,
                        interval_start=None,
                        intent={
                            "direction": direction.upper(),
                            "reason": "supervised_reentry",
                            "phase": "A_BASELINE",
                            "reentry_request_id": request_id,
                            "baseline": baseline,
                            "primary_failure_reason": primary_failure,
                        },
                        authorization_allowed=report.ready,
                        blockers=report.reason_codes,
                        requested_state="BASELINE",
                    )
                    finalize_action(
                        session,
                        baseline_command_id,
                        observed_state="LOCAL_MSC",
                        physical=baseline,
                        result="baseline_ready" if report.ready else "baseline_blocked",
                        error_code=(",".join(report.reason_codes) or None),
                    )
                if not report.ready:
                    self._persist_reentry_status(
                        {
                            "kind": "supervised_reentry",
                            "request_id": request_id,
                            "phase": "A_BASELINE_BLOCKED",
                            "final_result": "blocked",
                            "primary_failure_reason": primary_failure,
                            "baseline": baseline,
                        }
                    )
                    raise ValueError(
                        "baseline blocked: " + ",".join(report.reason_codes)
                    )

                # Re-check after the observation window. The request is installed before
                # the persisted lockout is bypassed, so a crash cannot expose the planner.
                with self.store.session() as session:
                    if not is_locked_out(session, now=utcnow()):
                        raise ValueError("lockout changed during baseline evaluation")
                if self._manual_command is not None:
                    raise ValueError("a manual command was armed during baseline evaluation")
                command = self.request_manual_command(
                    direction=direction,
                    target_kw=target_kw,
                    duration_seconds=duration_seconds,
                    now=utcnow(),
                    request_id=request_id,
                    reason_codes=("supervised_reentry",),
                    completion_policy="verified_fallback_then_hold_lockout",
                    primary_failure_reason=primary_failure,
                    baseline=baseline,
                )
                status: dict[str, object] = {
                    "kind": "supervised_reentry",
                    "request_id": request_id,
                    "phase": "B_COMMAND",
                    "final_result": None,
                    "primary_failure_reason": primary_failure,
                    "baseline": baseline,
                    "completion_policy": ["verified_fallback", "hold_lockout"],
                    "expires_at": command.expires_at.isoformat(),
                }
                try:
                    with self.store.session() as session:
                        state = set_supervised_reentry_active(
                            session,
                            request_id=request_id,
                            now=command.requested_at,
                        )
                        state.armed_reason = json.dumps(status, sort_keys=True)
                except Exception:
                    self._manual_command = None
                    raise
                return {
                    "armed": True,
                    "request_id": request_id,
                    "completion_policy": ["verified_fallback", "hold_lockout"],
                    "phase": "B_COMMAND",
                    "baseline": baseline,
                }
            finally:
                await self._stop_battery_lease_renewal(stop_renewal, renewal_task)

    def manual_charge_status(self, now: dt.datetime | None = None) -> dict[str, object] | None:
        """Back-compat alias for :meth:`manual_command_status`."""
        return self.manual_command_status(now)

    # --- battery control ---------------------------------------------------
    def _manual_command_flows(
        self,
        manual: ManualCommandRequest,
        *,
        interval_start: dt.datetime,
        dt_hours: float,
    ):
        """Translate a manual request into the plan-flow snapshot for its direction.

        Routing energy through the same ``PlanFlowSnapshot`` the planner uses keeps every
        gate, cut-off, and expected-grid-bound check identical to plan-driven commands.
        DISCHARGE keeps both grid flows at zero so any measured export trips
        ``unplanned_export``; EXPORT declares the export flow so ``battery_export_enabled``
        is required and the export bounds are verified.
        """
        from .battery_control import PlanFlowSnapshot

        energy = manual.target_kw * dt_hours
        grid_to_battery = energy if manual.direction == "CHARGE" else 0.0
        battery_to_load = energy if manual.direction == "DISCHARGE" else 0.0
        battery_to_grid = energy if manual.direction == "EXPORT" else 0.0
        flows = PlanFlowSnapshot(
            interval_start=interval_start,
            dt_hours=dt_hours,
            pv_to_battery_kwh=0.0,
            grid_to_battery_kwh=grid_to_battery,
            battery_to_load_kwh=battery_to_load,
            battery_to_grid_kwh=battery_to_grid,
            battery_to_ev_kwh=0.0,
            grid_import_kwh=grid_to_battery,
            grid_export_kwh=battery_to_grid,
        )
        return flows, manual.reason_codes or _MANUAL_COMMAND_REASON_CODES[manual.direction]

    def build_battery_control_intent(self, now: dt.datetime | None = None):
        """Select the plan interval containing now and translate it to a typed intent."""
        from .battery_control import PlanFlowSnapshot, intent_from_plan_flows
        from .safety import select_current_interval

        now = now or utcnow()
        s = self.settings
        manual = self.active_manual_command(now)
        with self.store.session() as session:
            run = session.execute(
                select(Run)
                .where(Run.status.in_(("ok", "low_confidence")))
                .order_by(Run.ts.desc())
                .limit(1)
            ).scalar_one_or_none()
            if run is None and manual is None:
                raise ValueError("no successful plan available")
            steps = [] if run is None else (
                session.execute(
                    select(PlanStep)
                    .where(PlanStep.run_id == run.run_id)
                    .order_by(PlanStep.interval_start)
                )
                .scalars()
                .all()
            )
        starts = [_aware(step.interval_start) for step in steps]
        selected = select_current_interval(
            starts, now=now, step_minutes=s.step_minutes, tz=s.tz
        )
        if selected is None:
            if manual is None:
                raise ValueError("no current plan interval")
            # The optimiser often starts at the next 15-minute slot, so there is a
            # gap with no current plan interval. A manual charge still has to run.
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(s.tz)
            local = now.astimezone(zone)
            minute = (local.minute // s.step_minutes) * s.step_minutes
            local_start = local.replace(minute=minute, second=0, microsecond=0)
            interval_start = local_start.astimezone(dt.UTC)
            interval_end = interval_start + dt.timedelta(minutes=s.step_minutes)
            dt_hours = s.step_minutes / 60.0
        else:
            interval_start, interval_end = selected
            step = next(st for st in steps if _aware(st.interval_start) == interval_start)
            dt_hours = step.dt_hours
        expiry = interval_end
        reason_codes: tuple[str, ...] = ()
        if manual is not None:
            # Reuse the plan-flow translation so the manual intent carries the same gate
            # check, cut-off, and expected grid bounds the verifier relies on.
            flows, reason_codes = self._manual_command_flows(
                manual, interval_start=interval_start, dt_hours=dt_hours
            )
            expiry = min(interval_end, manual.expires_at)
        else:
            flows = PlanFlowSnapshot(
                interval_start=interval_start,
                dt_hours=step.dt_hours,
                pv_to_battery_kwh=step.pv_to_battery_kwh,
                grid_to_battery_kwh=step.grid_to_battery_kwh,
                battery_to_load_kwh=step.battery_to_load_kwh,
                battery_to_grid_kwh=step.battery_to_grid_kwh,
                battery_to_ev_kwh=0.0,
                grid_import_kwh=step.grid_to_load_kwh + step.grid_to_battery_kwh,
                grid_export_kwh=step.pv_to_grid_kwh + step.battery_to_grid_kwh,
                pv_to_grid_kwh=step.pv_to_grid_kwh,
            )
        intent = intent_from_plan_flows(
            flows,
            settings=s,
            source_run_id=(
                None if run is None or run.run_id is None else abs(hash(run.run_id)) % (10**9)
            ),
            now=now,
            expiry=expiry,
            reason_codes=reason_codes,
        )
        plan_age = 0.0 if run is None else max(0.0, (now - _aware(run.ts)).total_seconds())
        return intent, None if run is None else run.run_id, interval_start, plan_age

    def _previous_control_context(self, now: dt.datetime):
        """Recover the last direction and battery power for reversal and ramp limits.

        A fresh SigenergyController is built every cycle, so its in-process
        ``_last_direction`` always starts at IDLE and would skip the neutral dwell on
        charge/discharge reversal. Persisted controller state survives the cycle, and
        measured battery power is the physically meaningful ramp baseline. Missing or
        stale telemetry yields 0.0, which clamps the next command to a single step.
        """
        from .battery_control import direction_from_controller_state
        from .control_store import ensure_controller_state

        s = self.settings
        with self.store.session() as session:
            state = ensure_controller_state(session)
            previous_direction = direction_from_controller_state(state.state)
            tele = session.execute(
                select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
            ).scalar_one_or_none()
        previous_power_kw = 0.0
        if tele is not None:
            age = max(0.0, (now - _aware(tele.ts)).total_seconds())
            if age <= s.battery_control_max_telemetry_age_seconds:
                previous_power_kw = abs(
                    (tele.batt_charge_kw or 0.0) - (tele.batt_discharge_kw or 0.0)
                )
        return previous_direction, previous_power_kw

    async def control_battery(
        self, now: dt.datetime | None = None, *, force_fallback: bool = False
    ) -> dict[str, object]:
        """Lease, authorize, optionally actuate, audit, and publish battery control status."""
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict", "command_id": str(uuid.uuid4())}
            stop_renewal, lease_lost, renewal_task = lease
            try:
                return await self._control_battery_locked(
                    now=now,
                    force_fallback=force_fallback,
                    lease_lost=lease_lost,
                )
            finally:
                await self._stop_battery_lease_renewal(stop_renewal, renewal_task)

    def _start_battery_lease(self) -> tuple[asyncio.Event, asyncio.Event, asyncio.Task] | None:
        from .control_store import try_acquire_lease

        s = self.settings
        with self.store.session() as session:
            acquired = try_acquire_lease(
                session,
                owner_id=self.controller_owner_id,
                ttl_seconds=s.battery_control_lease_ttl_seconds,
            )
        if not acquired:
            return None
        stop = asyncio.Event()
        lost = asyncio.Event()
        task = asyncio.create_task(self._renew_battery_lease(stop, lost))
        return stop, lost, task

    async def _renew_battery_lease(self, stop: asyncio.Event, lost: asyncio.Event) -> None:
        from .control_store import renew_lease

        s = self.settings
        while not stop.is_set():
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=s.battery_control_lease_renew_interval_seconds
                )
                return
            except TimeoutError:
                pass
            with self.store.session() as session:
                renewed = renew_lease(
                    session,
                    owner_id=self.controller_owner_id,
                    ttl_seconds=s.battery_control_lease_ttl_seconds,
                )
            if not renewed:
                lost.set()
                logger.error("battery control lease lost during transaction")
                return

    async def _stop_battery_lease_renewal(
        self, stop: asyncio.Event, task: asyncio.Task
    ) -> None:
        stop.set()
        await task

    async def _control_battery_locked(
        self,
        *,
        now: dt.datetime | None,
        force_fallback: bool,
        lease_lost: asyncio.Event,
    ) -> dict[str, object]:
        from .battery_control import ControlDirection, cap_non_export_discharge, clamp_intent_power
        from .control_store import (
            ensure_controller_state,
            expire_lockout_if_due,
            finalize_action,
            is_locked_out,
            persist_pending_action,
            set_lockout,
        )
        from .sigenergy_control import SigenergyController

        now = now or utcnow()
        s = self.settings
        command_id = str(uuid.uuid4())
        reentry = self._manual_command
        is_reentry = bool(
            reentry
            and reentry.completion_policy == "verified_fallback_then_hold_lockout"
        )
        if is_reentry and reentry is not None and now >= reentry.expires_at:
            return await self._complete_supervised_reentry_locked(
                reentry, lease_lost=lease_lost, now=now
            )
        if not is_reentry:
            with self.store.session() as session:
                expire_lockout_if_due(session, now=now)

        if force_fallback:
            return await self._fallback_battery_locked(
                "force_fallback", command_id=command_id, lease_lost=lease_lost
            )

        with self.store.session() as session:
            locked_out = is_locked_out(session, now=now)
            state = ensure_controller_state(session)
            path_loss_recovery_needed = (
                locked_out and state.lockout_reason == "fallback_ha_unreachable"
            )
            if locked_out and not path_loss_recovery_needed and not is_reentry:
                return {"result": "lockout", "command_id": command_id}

        if path_loss_recovery_needed and not is_reentry:
            return await self._reconcile_path_loss_recovery_locked(lease_lost)

        shadow = not s.battery_actuation_live

        try:
            intent, run_id, interval_start, plan_age = self.build_battery_control_intent(now)
        except ValueError as exc:
            if shadow:
                with self.store.session() as session:
                    persist_pending_action(
                        session,
                        command_id=command_id,
                        source_run_id=None,
                        interval_start=None,
                        intent={"direction": "IDLE", "shadow": True, "error": str(exc)},
                        authorization_allowed=False,
                        blockers=[f"stale_plan:{exc}"],
                        requested_state="IDLE",
                    )
                    finalize_action(
                        session,
                        command_id,
                        observed_state="DISARMED",
                        physical={"shadow": True, "ha_writes": 0},
                        result="shadow",
                        error_code=f"stale_plan:{exc}"[:64],
                    )
                return {
                    "result": "shadow",
                    "command_id": command_id,
                    "blockers": [f"stale_plan:{exc}"],
                }
            reason = f"stale_plan:{exc}"[:60]
            return await self._fallback_battery_locked(
                reason, command_id=command_id, lease_lost=lease_lost
            )

        # Ramp-limit before persisting so the audit records what is actually commanded,
        # and so dry-run previews the same power the live path would write.
        previous_direction, previous_power_kw = self._previous_control_context(now)
        intent = clamp_intent_power(intent, settings=s, previous_power_kw=previous_power_kw)

        instantaneous_net_load_kw: float | None = None
        non_export_discharge_cap_kw: float | None = None
        safety, evidence = await self._evaluate_battery_authorization(
            intent,
            now=now,
            interval_start=interval_start,
            plan_age=plan_age,
            lease_held=True,
            shadow=shadow,
            source_run_id=run_id,
            supervised_reentry=is_reentry,
        )
        if (
            safety.control_authorized
            and not shadow
            and intent.direction == ControlDirection.DISCHARGE
            and not intent.export
        ):
            instantaneous_net_load_kw = await self._instantaneous_net_load_kw(now)
            if instantaneous_net_load_kw is None:
                return await self._fallback_battery_locked(
                    "non_export_discharge_net_load_unavailable",
                    command_id=command_id,
                    lease_lost=lease_lost,
                )
            non_export_discharge_cap_kw = max(
                0.0, instantaneous_net_load_kw - s.battery_control_deadband_kw
            )
            intent = cap_non_export_discharge(
                intent,
                net_load_kw=instantaneous_net_load_kw,
                import_margin_kw=s.battery_control_deadband_kw,
            )
            if intent.requested_power_kw < s.battery_control_deadband_kw:
                return await self._fallback_battery_locked(
                    "non_export_discharge_no_headroom",
                    command_id=command_id,
                    lease_lost=lease_lost,
                )
        intent_payload = {
            "direction": intent.direction.value,
            "requested_power_kw": intent.requested_power_kw,
            "cutoff_soc_pct": intent.cutoff_soc_pct,
            "expiry": intent.expiry.isoformat(),
            "grid_charge": intent.grid_charge,
            "export": intent.export,
            "expected_grid_direction": intent.expected_grid_direction,
            "expected_grid_kw_min": intent.expected_grid_kw_min,
            "expected_grid_kw_max": intent.expected_grid_kw_max,
            "expected_financial_value_pln": intent.expected_financial_value_pln,
            "reason_codes": list(intent.reason_codes),
            "instantaneous_net_load_kw": instantaneous_net_load_kw,
            "non_export_discharge_cap_kw": non_export_discharge_cap_kw,
            "shadow": shadow,
            "evidence": evidence,
        }
        if manual := self.active_manual_command(now):
            intent_payload.update(
                {
                    "reentry_request_id": (
                        manual.request_id
                        if manual.completion_policy == "verified_fallback_then_hold_lockout"
                        else None
                    ),
                    "completion_policy": manual.completion_policy,
                    "primary_failure_reason": manual.primary_failure_reason,
                    "baseline": manual.baseline,
                }
            )
        with self.store.session() as session:
            persist_pending_action(
                session,
                command_id=command_id,
                source_run_id=run_id,
                interval_start=interval_start,
                intent=intent_payload,
                authorization_allowed=safety.control_authorized,
                blockers=safety.control_blockers,
                requested_state=intent.direction.value,
            )

        if shadow:
            # Hard no-write boundary: never instantiate SigenergyController / HaClient here.
            with self.store.session() as session:
                finalize_action(
                    session,
                    command_id,
                    observed_state="DISARMED",
                    physical={
                        "shadow": True,
                        "ha_writes": 0,
                        "would_authorize": evidence.get("would_authorize", False),
                    },
                    result="shadow",
                    error_code=(
                        None
                        if evidence.get("would_authorize")
                        else (",".join(safety.control_blockers) or "not_authorized")[:64]
                    ),
                )
            return {
                "result": "shadow",
                "command_id": command_id,
                "direction": intent.direction.value,
                "requested_power_kw": intent.requested_power_kw,
                "authorized": safety.control_authorized,
                "would_authorize": evidence.get("would_authorize", False),
                "blockers": safety.control_blockers,
                "source_run_id": run_id,
                "interval_start": interval_start.isoformat(),
            }

        if not safety.control_authorized:
            blocker_code = ",".join(safety.control_blockers) or "not_authorized"
            with self.store.session() as session:
                finalize_action(
                    session,
                    command_id,
                    observed_state=None,
                    physical=None,
                    result="blocked",
                    error_code=blocker_code[:64],
                )
            reason = f"control_blocked:{blocker_code}"[:64]
            fallback = await self._fallback_battery_locked(reason, lease_lost=lease_lost)
            return {
                **fallback,
                "blocked_command_id": command_id,
                "blockers": safety.control_blockers,
            }

        async with HaClient(
            s.ha_url,
            s.ha_token,
            verify_ssl=s.ha_verify_ssl,
        ) as ha:
            controller = SigenergyController(ha, s)
            outcome = await controller.apply_intent(
                intent,
                previous_direction=previous_direction,
                cancel_event=lease_lost,
            )

        with self.store.session() as session:
            finalize_action(
                session,
                command_id,
                observed_state=(
                    outcome.control.observed_state.value
                    if outcome.control.observed_state
                    else None
                ),
                physical={
                    "verified": outcome.control.physical_verified,
                    # Preserve the initiating command rejection separately from an
                    # unverified fallback's terminal error code.
                    "primary_failure_reason": getattr(
                        outcome, "trigger_failure_reason", None
                    ),
                    "entity_readback": outcome.control.entity_readback,
                    "fallback_terminal_reason": (
                        None
                        if outcome.control.physical_verified
                        else outcome.control.failure_reason
                    ),
                    "phase_timings_ms": getattr(outcome, "phase_timings_ms", {}),
                },
                result="ok" if outcome.control.failure_reason is None else "failed",
                error_code=(
                    outcome.control.failure_reason[:64]
                    if outcome.control.failure_reason is not None
                    else None
                ),
                latency_ms=outcome.control.latency_ms,
            )
            state = ensure_controller_state(session)
            primary_failure = (
                getattr(outcome, "trigger_failure_reason", None)
                or outcome.control.failure_reason
            )
            if primary_failure is not None:
                state.consecutive_failures = int(state.consecutive_failures or 0) + 1
                if outcome.control.physical_verified and outcome.control.observed_state is not None:
                    state.state = outcome.control.observed_state.value
                state.updated_at = now
            retry_limit_exceeded = state.consecutive_failures > s.battery_control_retry_limit
            if outcome.lockout or retry_limit_exceeded:
                set_lockout(
                    session,
                    reason=(
                        outcome.control.lockout_reason
                        or primary_failure
                        or "control_failure"
                    ),
                    duration_seconds=s.battery_control_lockout_duration_seconds,
                    now=now,
                )
            elif outcome.control.failure_reason is None:
                state.state = (
                    outcome.control.observed_state.value
                    if outcome.control.observed_state
                    else state.state
                )
                state.last_successful_command_id = command_id
                state.consecutive_failures = 0
                state.updated_at = now
        if is_reentry and reentry is not None and outcome.control.failure_reason is not None:
            self._manual_command = None
            self._finalize_supervised_reentry_hold(
                reentry,
                fallback_verified=bool(outcome.control.physical_verified),
                fallback={
                    "result": "fallback",
                    "command_id": command_id,
                    "verified": bool(outcome.control.physical_verified),
                    "failure_reason": outcome.control.failure_reason,
                    "evidence": outcome.control.entity_readback,
                },
                now=now,
            )
        return {
            "result": "ok" if outcome.control.failure_reason is None else "failed",
            "command_id": command_id,
            "failure_reason": outcome.control.failure_reason,
        }

    async def _instantaneous_net_load_kw(self, now: dt.datetime) -> float | None:
        """Read the live load ceiling used only for non-export discharge."""
        from .ha_client import ENTITY_CONSUMED_POWER, ENTITY_PV_POWER

        s = self.settings
        try:
            async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
                states = await ha.get_states([ENTITY_CONSUMED_POWER, ENTITY_PV_POWER])
        except Exception as exc:
            logger.warning("instantaneous net-load read unavailable: %s", exc)
            return None

        load = states.get(ENTITY_CONSUMED_POWER)
        pv = states.get(ENTITY_PV_POWER)
        if load is None or pv is None:
            return None
        load_kw = load.as_float()
        pv_kw = pv.as_float()
        if (
            load_kw is None
            or pv_kw is None
            or not math.isfinite(load_kw)
            or not math.isfinite(pv_kw)
            or load.last_updated is None
        ):
            return None
        max_age = s.battery_control_max_telemetry_age_seconds
        if max(0.0, (now - _aware(load.last_updated)).total_seconds()) > max_age:
            return None
        # Sigen's PV sensor pins at zero overnight, so age is meaningful only when non-zero.
        if (
            abs(pv_kw) > 1e-9
            and (
                pv.last_updated is None
                or max(0.0, (now - _aware(pv.last_updated)).total_seconds()) > max_age
            )
        ):
            return None
        return max(0.0, load_kw - pv_kw)

    async def _complete_supervised_reentry_locked(
        self,
        request: ManualCommandRequest,
        *,
        lease_lost: asyncio.Event,
        now: dt.datetime,
    ) -> dict[str, object]:
        """Run state B -> restored state A, then retain the operator hold."""
        self._manual_command = None
        status = self.supervised_reentry_status() or {}
        status["phase"] = "A_RESTORING"
        self._persist_reentry_status(status)
        fallback = await self._fallback_battery_locked(
            "supervised_reentry_expired",
            lease_lost=lease_lost,
            reentry_request_id=request.request_id,
        )
        verified = bool(fallback.get("verified"))
        self._finalize_supervised_reentry_hold(
            request, fallback_verified=verified, fallback=fallback, now=now
        )
        return {
            "result": "supervised_reentry_complete",
            "request_id": request.request_id,
            "fallback": fallback,
            "lockout_held": True,
        }

    def _finalize_supervised_reentry_hold(
        self,
        request: ManualCommandRequest,
        *,
        fallback_verified: bool,
        fallback: dict[str, object],
        now: dt.datetime,
    ) -> None:
        from .control_store import (
            finalize_action,
            persist_pending_action,
            set_supervised_reentry_hold,
        )

        command_id = str(uuid.uuid4())
        final_result = "restored_and_held" if fallback_verified else "restore_unverified_held"
        with self.store.session() as session:
            persist_pending_action(
                session,
                command_id=command_id,
                source_run_id=None,
                interval_start=None,
                intent={
                    "direction": "HOLD_LOCKOUT",
                    "reason": "supervised_reentry",
                    "phase": "A_FINAL",
                    "reentry_request_id": request.request_id,
                    "primary_failure_reason": request.primary_failure_reason,
                    "baseline": request.baseline,
                    "fallback": fallback,
                },
                authorization_allowed=True,
                blockers=[],
                requested_state="LOCKOUT",
            )
            finalize_action(
                session,
                command_id,
                observed_state="LOCKOUT",
                physical={"fallback": fallback, "verified": fallback_verified},
                result=final_result,
            )
            set_supervised_reentry_hold(
                session,
                request_id=request.request_id,
                fallback_verified=fallback_verified,
                now=now,
            )
        self._persist_reentry_status(
            {
                "kind": "supervised_reentry",
                "request_id": request.request_id,
                "phase": "A_FINAL_HOLD",
                "final_result": final_result,
                "primary_failure_reason": request.primary_failure_reason,
                "baseline": request.baseline,
                "fallback": fallback,
                "completion_policy": ["verified_fallback", "hold_lockout"],
            }
        )

    async def fallback_battery(
        self, reason: str, *, command_id: str | None = None
    ) -> dict[str, object]:
        """Serialize a plan-independent restore with every other battery write."""
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict", "command_id": command_id or str(uuid.uuid4())}
            stop_renewal, lease_lost, renewal_task = lease
            try:
                return await self._fallback_battery_locked(
                    reason, command_id=command_id, lease_lost=lease_lost
                )
            finally:
                await self._stop_battery_lease_renewal(stop_renewal, renewal_task)

    async def _fallback_battery_locked(
        self,
        reason: str,
        *,
        command_id: str | None = None,
        lease_lost: asyncio.Event,
        reentry_request_id: str | None = None,
    ) -> dict[str, object]:
        """Plan-independent fallback to local EMS. Safe when optimizer is down."""
        from .control_store import (
            ensure_controller_state,
            finalize_action,
            persist_pending_action,
            set_lockout,
        )
        from .sigenergy_control import SigenergyController

        s = self.settings
        command_id = command_id or str(uuid.uuid4())
        with self.store.session() as session:
            persist_pending_action(
                session,
                command_id=command_id,
                source_run_id=None,
                interval_start=None,
                intent={
                    "direction": "FALLBACK",
                    "reason": reason,
                    "reentry_request_id": reentry_request_id,
                    "control_reason": (
                        "supervised_reentry" if reentry_request_id else None
                    ),
                },
                authorization_allowed=True,
                blockers=[],
                requested_state="FALLBACK",
            )

        if not s.battery_actuation_live or not s.ha_token:
            with self.store.session() as session:
                finalize_action(
                    session,
                    command_id,
                    observed_state="DISARMED",
                    physical=None,
                    result="fallback_recorded",
                    error_code=reason,
                )
                state = ensure_controller_state(session)
                state.last_fallback_at = utcnow()
                state.last_fallback_verified = False
                state.state = "DISARMED"
            return {
                "result": "fallback_recorded",
                "command_id": command_id,
                "reason": reason,
                "verified": False,
            }

        try:
            async with HaClient(
                s.ha_url,
                s.ha_token,
                verify_ssl=s.ha_verify_ssl,
            ) as ha:
                outcome = await SigenergyController(ha, s).fallback(reason, command_id=command_id)
        except Exception as exc:  # Preserve an auditable lockout if fallback cannot reach HA.
            logger.error("battery fallback could not reach Home Assistant: %s", exc)
            now = utcnow()
            with self.store.session() as session:
                finalize_action(
                    session,
                    command_id,
                    observed_state="LOCKOUT",
                    physical={
                        "verified": False,
                        "ha_reachable": False,
                        "trigger_reason": reason,
                        "fallback_terminal_reason": "fallback_ha_unreachable",
                    },
                    result="fallback_unreachable",
                    error_code=reason,
                )
                state = ensure_controller_state(session)
                state.last_fallback_at = now
                state.last_fallback_verified = False
                set_lockout(
                    session,
                    reason="fallback_ha_unreachable",
                    duration_seconds=s.battery_control_lockout_duration_seconds,
                    now=now,
                )
            return {
                "result": "fallback_unreachable",
                "command_id": command_id,
                "reason": reason,
                "verified": False,
            }

        verified = bool(outcome.control.physical_verified)
        requires_lockout = bool(getattr(outcome, "lockout", False)) or not verified
        with self.store.session() as session:
            finalize_action(
                session,
                command_id,
                observed_state=(
                    "LOCKOUT"
                    if requires_lockout
                    else (
                        outcome.control.observed_state.value
                        if outcome.control.observed_state
                        else "FALLBACK"
                    )
                ),
                physical={
                    "verified": verified,
                    "entity_readback": getattr(outcome.control, "entity_readback", {}),
                    "trigger_reason": reason,
                    "failure_reason": getattr(outcome.control, "failure_reason", None),
                    "fallback_terminal_reason": (
                        None
                        if verified
                        else getattr(outcome.control, "failure_reason", None)
                    ),
                    "phase_timings_ms": getattr(outcome, "phase_timings_ms", {}),
                },
                result="fallback",
                error_code=reason,
                latency_ms=outcome.control.latency_ms,
            )
            state = ensure_controller_state(session)
            state.last_fallback_at = utcnow()
            state.last_fallback_verified = verified
            if requires_lockout:
                set_lockout(
                    session,
                    reason=(
                        getattr(outcome.control, "failure_reason", None)
                        or "fallback_unverified"
                    )[:64],
                    duration_seconds=s.battery_control_lockout_duration_seconds,
                )
            else:
                state.state = (
                    outcome.control.observed_state.value
                    if outcome.control.observed_state
                    else "FALLBACK"
                )
        return {
            "result": "fallback",
            "command_id": command_id,
            "reason": reason,
            "verified": bool(outcome.control.physical_verified),
        }

    async def reconcile_path_loss_recovery(self) -> dict[str, object]:
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict"}
            stop_renewal, lease_lost, renewal_task = lease
            try:
                return await self._reconcile_path_loss_recovery_locked(lease_lost)
            finally:
                await self._stop_battery_lease_renewal(stop_renewal, renewal_task)

    async def _reconcile_path_loss_recovery_locked(
        self, lease_lost: asyncio.Event
    ) -> dict[str, object]:
        """Make one OFF-only restore attempt after an HA-path-loss lockout.

        Economic control stays paused until the backoff expires (or an operator
        clears lockout). This never turns Remote EMS on.
        """
        from .control_store import claim_path_loss_recovery, ensure_controller_state

        s = self.settings
        if not s.battery_actuation_live:
            return {"result": "reconnect_reconcile_disarmed"}

        with self.store.session() as session:
            state = ensure_controller_state(session)
            if state.lockout_reason != "fallback_ha_unreachable":
                return {"result": "reconnect_reconcile_not_needed"}
            if not claim_path_loss_recovery(session):
                return {"result": "reconnect_recovery_already_claimed"}

        result = await self._fallback_battery_locked(
            "reconnect_after_path_loss", lease_lost=lease_lost
        )
        verified = bool(result.get("verified"))
        with self.store.session() as session:
            state = ensure_controller_state(session)
            state.state = "LOCKOUT"
            state.lockout_reason = (
                "path_recovered_restore_verified"
                if result.get("result") == "fallback" and verified
                else "path_loss_recovery_attempted_unverified"
            )
            state.updated_at = utcnow()
            if result.get("result") == "fallback" and verified:
                return {"result": "reconnect_restore_verified", "fallback": result}
        return {"result": "reconnect_restore_unverified", "fallback": result}

    async def reconcile_battery_on_startup(self) -> dict[str, object]:
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict"}
            stop_renewal, lease_lost, renewal_task = lease
            try:
                return await self._reconcile_battery_on_startup_locked(lease_lost)
            finally:
                await self._stop_battery_lease_renewal(stop_renewal, renewal_task)

    async def _reconcile_battery_on_startup_locked(
        self, lease_lost: asyncio.Event
    ) -> dict[str, object]:
        """Never trust persisted desired state; fall back if Remote EMS is unexpectedly on."""
        from .control_store import ensure_controller_state, list_pending_actions

        s = self.settings
        with self.store.session() as session:
            ensure_controller_state(session)
            for pending in list_pending_actions(session):
                pending.result = "abandoned_on_restart"
                pending.error_code = "restart_recovery"
                pending.updated_at = utcnow()

        if not s.battery_actuation_live or not s.ha_token:
            return {"result": "disarmed_startup"}

        try:
            async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
                remote = await ha.get_state(s.battery_control_remote_ems_switch_entity)
        except Exception as exc:  # HA state unknown is an unsafe restart condition.
            logger.error("startup Remote EMS state could not be read: %s", exc)
            return await self._fallback_battery_locked(
                "startup_remote_ems_unknown", lease_lost=lease_lost
            )
        if remote is not None and remote.state == "on":
            return await self._fallback_battery_locked(
                "startup_remote_ems_on", lease_lost=lease_lost
            )
        return {"result": "startup_ok"}

    async def shutdown_battery_control(self) -> dict[str, object]:
        from .control_store import release_lease

        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict"}
            stop_renewal, lease_lost, renewal_task = lease
            try:
                result = await self._fallback_battery_locked("shutdown", lease_lost=lease_lost)
            finally:
                await self._stop_battery_lease_renewal(stop_renewal, renewal_task)
                with self.store.session() as session:
                    release_lease(session, owner_id=self.controller_owner_id)
            return result

    async def publish_battery_heartbeat(self) -> None:
        """Lightweight heartbeat independent of optimisation."""
        from .control_store import ensure_controller_state, lease_held_by
        from .mqtt_publish import BatteryControlMqttState
        from .store import ControlAction

        now = utcnow()
        s = self.settings
        with self.store.session() as session:
            state = ensure_controller_state(session)
            lease_held = lease_held_by(
                session, owner_id=self.controller_owner_id, now=now
            )
            if not lease_held:
                return
            state.last_heartbeat_at = now
            state.updated_at = now
            last = session.execute(
                select(ControlAction).order_by(ControlAction.created_at.desc()).limit(1)
            ).scalar_one_or_none()
            blockers = ""
            last_result = "none"
            if last is not None:
                last_result = last.result
                blockers = last.error_code or ""
            armed = s.battery_actuation_live
            effective = "DRY_RUN"
            if state.lockout_until is not None and _aware(state.lockout_until) > now:
                effective = "LOCKOUT"
            elif armed:
                effective = state.state
            payload = {
                "ts": now.isoformat(),
                "state": state.state,
                "owner_id": self.controller_owner_id,
                "expires_at": (
                    now + dt.timedelta(seconds=s.battery_control_heartbeat_expiry_seconds)
                ).isoformat(),
                "lockout": bool(state.lockout_until and _aware(state.lockout_until) > now),
            }
            mqtt_state = BatteryControlMqttState(
                battery_control_state=state.state,
                battery_control_effective=effective,
                battery_control_last_result=last_result,
                battery_control_blockers=blockers,
                battery_control_armed=armed,
                battery_control_lease_held=lease_held,
                battery_control_watchdog_healthy=False,
            )
        if self._mqtt is not None:
            try:
                self._mqtt.publish_battery_heartbeat(payload)
                self._mqtt.publish_battery_control_state(mqtt_state)
            except Exception as exc:  # pragma: no cover
                logger.warning("battery heartbeat publish failed: %s", exc)


    async def _watchdog_health(self, now: dt.datetime) -> tuple[bool, str]:
        """Read independent HA readiness and acknowledgement, failing closed on any gap."""
        s = self.settings
        if not (
            s.ha_token
            and s.battery_control_watchdog_health_entity
            and s.battery_control_watchdog_ack_entity
        ):
            return False, "watchdog_mapping_missing"
        try:
            async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
                states = await ha.get_states(
                    [
                        s.battery_control_watchdog_health_entity,
                        s.battery_control_watchdog_ack_entity,
                    ]
                )
        except Exception as exc:
            logger.warning("watchdog health check unavailable: %s", exc)
            return False, "watchdog_health_unavailable"
        return watchdog_health_from_ha(
            states.get(s.battery_control_watchdog_health_entity),
            states.get(s.battery_control_watchdog_ack_entity),
            now=now,
            timezone=s.tz,
            expiry_seconds=s.battery_control_heartbeat_expiry_seconds,
        )

    async def _evaluate_battery_authorization(
        self,
        intent,
        *,
        now: dt.datetime,
        interval_start: dt.datetime,
        plan_age: float,
        lease_held: bool,
        shadow: bool,
        source_run_id: str | None,
        supervised_reentry: bool = False,
    ) -> tuple[SafetyReport, dict[str, object]]:
        """Build live-control SafetyInputs from real store evidence (fail-closed)."""
        from .battery_control import ControlDirection
        from .control_store import ensure_controller_state
        from .watchdog import HeartbeatSample, heartbeat_is_healthy

        s = self.settings
        economic = (
            not supervised_reentry
            and intent.direction in {ControlDirection.CHARGE, ControlDirection.DISCHARGE}
        )
        soc_pct, soc_age = self._latest_soc_with_age(now)
        telemetry_stale, stale_reasons = self._telemetry_stale(now)
        if supervised_reentry and self._manual_command is not None:
            baseline = self._manual_command.baseline or {}
            baseline_soc = baseline.get("soc_pct")
            soc_pct = float(baseline_soc) if isinstance(baseline_soc, (int, float)) else None
            soc_age = 0.0
            telemetry_stale = False
            stale_reasons = []

        with self.store.session() as session:
            tele = session.execute(
                select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
            ).scalar_one_or_none()
            price_floor = now.replace(minute=0, second=0, microsecond=0)
            price = session.execute(
                select(Price).where(Price.interval_start == price_floor)
            ).scalar_one_or_none()
            state = ensure_controller_state(session)
            heartbeat_at = state.last_heartbeat_at
            consecutive_failures = int(state.consecutive_failures or 0)
            source_run = session.get(Run, source_run_id) if source_run_id is not None else None
            forecast_rows = (
                session.execute(select(Forecast).where(Forecast.run_id == source_run_id))
                .scalars()
                .all()
            )

        def forecast_ok(kind: str) -> bool:
            confidences = [row.confidence for row in forecast_rows if row.kind == kind]
            return bool(confidences) and all(value == "ok" for value in confidences)

        have_pv_forecast = forecast_ok("pv")
        have_load_forecast = forecast_ok("load")
        plan_status_ok = source_run is not None and source_run.status == "ok"

        telemetry_ages: dict[str, float | None] = {
            "soc": soc_age,
            "battery_power": None,
            "grid_import": None,
            "grid_export": None,
        }
        corroborating = False
        if tele is not None:
            age = max(0.0, (now - _aware(tele.ts)).total_seconds())
            telemetry_ages["battery_power"] = age
            telemetry_ages["grid_import"] = age
            telemetry_ages["grid_export"] = age
            corroborating = supervised_reentry or (
                age <= s.battery_control_max_telemetry_age_seconds
                and (
                    tele.batt_charge_kw is not None
                    or tele.batt_discharge_kw is not None
                    or tele.grid_import_kw is not None
                    or tele.grid_export_kw is not None
                )
            )

        buy = price.buy_gross if price is not None else None
        sell = price.sell_gross if price is not None else None
        price_is_real = bool(
            price is not None and price.source == "api" and buy is not None and sell is not None
        )
        price_age = (
            max(0.0, (now - _aware(price.fetched_at)).total_seconds())
            if price is not None
            else None
        )

        heartbeat = (
            HeartbeatSample(ts=_aware(heartbeat_at), retained=False)
            if heartbeat_at is not None
            else None
        )
        # A local publish timestamp is insufficient: HA must also report that its
        # independent fallback is ready and has ingested a current heartbeat.
        watchdog_healthy = False
        watchdog_reason = "watchdog_not_evaluated_dry_run"
        if s.mode == "control" and s.battery_control_enabled:
            ha_watchdog_healthy, watchdog_reason = await self._watchdog_health(now)
            watchdog_healthy = heartbeat_is_healthy(
                heartbeat,
                now=now,
                expiry_seconds=s.battery_control_heartbeat_expiry_seconds,
            ) and ha_watchdog_healthy
            if not watchdog_healthy and watchdog_reason == "ok":
                watchdog_reason = "local_heartbeat_stale"

        soc_at_boundary = False
        if soc_pct is not None:
            soc_at_boundary = (
                abs(soc_pct - s.battery_control_min_soc_pct) < 0.5
                or abs(soc_pct - s.battery_control_max_soc_pct) < 0.5
            )

        ev_live = self._latest_ev_telemetry()
        ev_fresh = bool(
            ev_live is not None
            and (now - _aware(ev_live.ts)).total_seconds()
            <= s.battery_control_max_telemetry_age_seconds
        )

        prices = self._future_prices(now)
        have_current_price = self._have_current_price(prices, now)
        known_hours = self._known_price_hours(prices, now)

        inputs = SafetyInputs(
            telemetry_stale=telemetry_stale,
            telemetry_stale_reasons=stale_reasons,
            have_current_price=have_current_price,
            have_pv_forecast=have_pv_forecast,
            have_load_forecast=have_load_forecast,
            known_price_hours=known_hours,
            horizon_hours=known_hours,  # control plans only over published prices
            min_price_hours=s.optimise_min_price_hours,
            mode_is_control=s.mode == "control",
            battery_control_enabled=s.battery_control_enabled,
            lease_held=lease_held,
            watchdog_healthy=watchdog_healthy,
            economic_action=economic,
            plan_status_ok=plan_status_ok,
            plan_age_seconds=plan_age,
            max_plan_age_seconds=s.battery_control_max_plan_age_seconds,
            max_telemetry_age_seconds=s.battery_control_max_telemetry_age_seconds,
            current_interval_start=interval_start,
            current_interval_end=interval_start + dt.timedelta(minutes=s.step_minutes),
            now=now,
            current_buy_price=buy,
            current_sell_price=sell,
            current_price_is_real=price_is_real,
            current_price_age_seconds=price_age,
            telemetry_ages_seconds=telemetry_ages,
            soc_pct=soc_pct,
            soc_update_age_seconds=soc_age,
            soc_at_boundary=soc_at_boundary,
            corroborating_power_fresh=corroborating,
            recent_command_failures=consecutive_failures,
            max_recent_command_failures=s.battery_control_retry_limit,
            ev_goal_active=False,
            ev_telemetry_fresh=ev_fresh,
        )
        safety = evaluate(inputs)
        gate_blockers = {"mode_not_control", "battery_control_disabled"}
        remaining = [b for b in safety.control_blockers if b not in gate_blockers]
        evidence: dict[str, object] = {
            "shadow": shadow,
            "plan_age_seconds": plan_age,
            "source_run_status": source_run.status if source_run is not None else None,
            "forecast_confidence": {
                "pv": "ok" if have_pv_forecast else "low_confidence_or_missing",
                "load": "ok" if have_load_forecast else "low_confidence_or_missing",
            },
            "price_is_real": price_is_real,
            "price_age_seconds": price_age,
            "price_fetched_at": price.fetched_at.isoformat() if price is not None else None,
            "telemetry_ts": tele.ts.isoformat() if tele is not None else None,
            "telemetry_ages_seconds": telemetry_ages,
            "soc_pct": soc_pct,
            "soc_age_seconds": soc_age,
            "corroborating_power_fresh": corroborating,
            "watchdog_healthy": watchdog_healthy,
            "watchdog_reason": watchdog_reason,
            "heartbeat_at": heartbeat_at.isoformat() if heartbeat_at is not None else None,
            "lease_held": lease_held,
            "would_authorize": not remaining,
            "non_gate_blockers": remaining,
        }
        return safety, evidence


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)
