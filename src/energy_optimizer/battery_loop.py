"""Persisted, bounded battery action lifecycle mixed into :class:`Service`."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from sqlalchemy import select

from .action_domain import ActionKind, ActionSample, ActionSpec, ActionStatus
from .action_store import (
    create_for_interval,
    get_in_flight,
    record_authorization,
    record_outcome,
    record_sample,
    release_unattempted_claim,
    transition,
)
from .battery_control import (
    BatteryControlIntent,
    ControlDirection,
    PlanModeSnapshot,
    intent_from_plan_mode,
)
from .battery_diagnostics import (
    limit_entities,
    power_snapshot,
    pv_first_charge_observation,
    record_pv_first_charge_context,
    record_response_incident,
    record_response_readmission,
)
from .capabilities import (
    EffectiveCapabilities,
    charge_command_limit_kw,
    export_command_limit_kw,
)
from .config import Settings
from .ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    HaClient,
    HaError,
    HaState,
)
from .mode_optimiser import Mode
from .mqtt_publish import MqttPublisher
from .notifications import (
    finish_notification_period,
    send_battery_notification,
    start_notification_period,
)
from .safety import SafetyReport, Status
from .store import (
    BatteryActionRow,
    BatteryNotificationPeriod,
    EvTelemetry,
    PlanStep,
    Price,
    Run,
    Store,
    Telemetry,
    utcnow,
)
from .watchdog import watchdog_health_from_ha

if TYPE_CHECKING:
    from .sigenergy_control import SigenergyControlResult

WatchdogHealth = tuple[bool, str]

logger = logging.getLogger(__name__)

# A replacement solve normally publishes a few seconds after the slot boundary.
# This is an absolute extension of the old slot, never a sliding timeout.
BOUNDARY_PLAN_GRACE_SECONDS = 10.0
# Match the regular control job's misfire allowance when bounding confirmation.
MONITOR_SCHEDULING_SLACK_SECONDS = 2.0
NEAR_FULL_SOC_PCT = 95.0


class BatteryMixin:
    """One-entry/monitor/cleanup controller for planner economic actions."""

    settings: Settings
    store: Store
    controller_owner_id: str
    _battery_control_lock: asyncio.Lock
    _ev_control_lock: asyncio.Lock
    _battery_lease_healthy: bool
    _last_battery_cycle_at: dt.datetime | None
    _battery_economic_shortfall: tuple[str, dt.datetime, dt.datetime] | None
    _charge_source_mismatch: tuple[str, dt.datetime] | None
    _mqtt: MqttPublisher | None
    _planning_in_progress: bool
    _watchdog_observation: tuple[dt.datetime, WatchdogHealth] | None = None

    @property
    def effective_capabilities(self) -> EffectiveCapabilities:
        raise NotImplementedError

    @property
    def capability_control_blockers(self) -> list[str]:
        raise NotImplementedError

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

    def build_battery_control_intent(
        self, now: dt.datetime | None = None
    ) -> tuple[BatteryControlIntent, str, dt.datetime, float]:
        """Translate the current planner mode into a bounded control intent."""
        now = now or utcnow()
        if self._planning_in_progress:
            raise ValueError("planning in progress")
        with self.store.session() as session:
            run = session.execute(
                select(Run)
                .order_by(Run.ts.desc())
                .limit(1)
            ).scalar_one_or_none()
            if run is None:
                raise ValueError("no planning attempt available")
            shadow_low_confidence = (
                run.status == "low_confidence" and not self.settings.battery_actuation_live
            )
            if run.status != "ok" and not shadow_low_confidence:
                raise ValueError(
                    f"latest planning attempt is not actionable: {run.status}"
                )
            steps = list(
                session.execute(
                    select(PlanStep)
                    .where(PlanStep.run_id == run.run_id)
                    .order_by(PlanStep.interval_start)
                ).scalars()
            )
        step = next((step for step in steps if _aware(step.interval_start) <= now
                     < _aware(step.interval_start) + dt.timedelta(hours=step.dt_hours)), None)
        if step is None:
            raise ValueError("no current plan interval")
        model_start = _aware(step.interval_start)
        interval_end = model_start + dt.timedelta(hours=step.dt_hours)
        interval_start = model_start.replace(
            minute=model_start.minute // self.settings.step_minutes * self.settings.step_minutes,
            second=0, microsecond=0,
        )
        plan_step = PlanModeSnapshot(
            interval_start=model_start,
            dt_hours=step.dt_hours,
            mode=Mode(step.planner_mode),
            commanded_battery_kwh=step.commanded_battery_kwh,
            grid_import_kwh=step.grid_import_kwh,
            grid_export_kwh=step.grid_export_kwh,
        )
        intent = intent_from_plan_mode(
            plan_step,
            settings=self.settings,
            capabilities=self.effective_capabilities,
            source_run_id=run.run_id,
            now=now,
            expiry=interval_end,
        )
        intent = replace(intent, interval_start=interval_start)
        age = max(0.0, (now - _aware(run.ts)).total_seconds())
        return intent, run.run_id, interval_start, age

    async def control_battery(
        self, now: dt.datetime | None = None, *, force_fallback: bool = False
    ) -> dict[str, object]:
        waiting = time.monotonic()
        async with self._battery_control_lock:
            self._battery_activity = {
                "started_at": utcnow().isoformat(), "phase": "control",
                "lock_wait_ms": (time.monotonic() - waiting) * 1000,
            }
            now = now or utcnow()
            lease = self._start_battery_lease()
            if lease is None:
                self._battery_activity = {}
                return {"result": "lease_conflict"}
            stop, lost, task = lease
            try:
                if force_fallback:
                    result = await self._restore_unowned_local("force_fallback", lost)
                else:
                    result = await self._drive_battery_action(now, lost)
                if result.get("result") in {"local_steady", "cancelled"}:
                    await self._finish_battery_notification(
                        now, str(result.get("reason", "plan changed"))
                    )
                if not lost.is_set():
                    self._last_battery_cycle_at = utcnow()
                return result
            finally:
                await self._stop_battery_lease_renewal(stop, task)
                self._battery_activity = {}

    def _control_diagnostic(self, action_id: str | None, event: dict[str, object]) -> None:
        from .action_store import record_diagnostic

        self._battery_activity = {
            **getattr(self, "_battery_activity", {}),
            "action_id": action_id, "phase": event["phase"],
        }
        with self.store.diagnostic_session() as session:
            record_diagnostic(session, action_id, event)

    async def _drive_battery_action(
        self, now: dt.datetime, lease_lost: asyncio.Event,
        *, continuation_from: BatteryActionRow | None = None,
    ) -> dict[str, object]:
        from .control_store import ensure_controller_state

        with self.store.session() as session:
            action = get_in_flight(session)
            controller_state = ensure_controller_state(session).state
        if action is not None and continuation_from is None:
            return await self._resume_action(action.action_id, now, lease_lost)
        if controller_state == "RECOVERY_REQUIRED":
            if continuation_from is not None:
                return {"result": "continuation_unavailable",
                        "reason": "controller_recovery_required"}
            return await self._restore_unowned_local("automatic_recovery", lease_lost)

        try:
            intent, run_id, interval_start, plan_age = self.build_battery_control_intent(now)
        except ValueError as exc:
            # LOCAL_MSC is the steady state. Missing/failed planning while no action owns
            # the inverter is not a reason to issue restorative writes.
            return {"result": "local_steady", "reason": str(exc)}
        if intent.direction is ControlDirection.IDLE:
            return {"result": "local_steady", "reason": "successor_local_or_subminimum",
                    "interval_start": interval_start.isoformat()}

        if not self.settings.battery_actuation_live:
            return {
                "result": "shadow",
                "direction": intent.direction.value,
                "requested_power_kw": intent.requested_power_kw,
                "source_run_id": run_id,
                "interval_start": interval_start.isoformat(),
            }

        kind = ActionKind(intent.kind)
        continuation_mode = None
        if continuation_from is not None:
            old = continuation_from
            physical = json.loads(old.physical_json or "{}")
            continuation_mode = physical.get("snapshot", {}).get("command_mode") or (
                physical.get("entity_readback", {}).get(
                    self.settings.battery_control_mode_select_entity,
                )
            )
            rejection = (
                "predecessor_owner_changed" if action is None or action.action_id != old.action_id
                else "predecessor_not_active" if old.status != ActionStatus.ACTIVE.value
                else "nonadjacent_successor" if interval_start != _aware(old.interval_end)
                else "direction_changed" if kind.value != old.kind
                else "cutoff_changed" if not intent.pv_export
                and intent.cutoff_soc_pct != old.cutoff_soc_pct
                else "command_mode_missing" if not intent.pv_export and not continuation_mode
                else "command_mode_changed"
                if intent.grid_charge and intent.charge_mode != continuation_mode
                else None
            )
            if rejection is not None:
                return {"result": "continuation_unavailable", "reason": rejection}
            if intent.pv_export:
                continuation_mode = None  # Local policy, never a remote command handoff.
            if intent.export:
                with self.store.session() as session:
                    telemetry = session.scalar(
                        select(Telemetry).order_by(Telemetry.ts.desc()).limit(1),
                    )
                if telemetry is None or telemetry.pv_kw is None:
                    return {"result": "continuation_unavailable", "reason": "pv_evidence_missing"}
                expected_mode = (
                    self.settings.battery_control_export_pv_command_mode
                    if telemetry.pv_kw > self.settings.battery_control_export_pv_threshold_kw
                    else self.settings.battery_control_export_command_mode
                )
                if expected_mode != continuation_mode:
                    return {"result": "continuation_unavailable", "reason": "command_mode_changed"}
        capabilities = self.effective_capabilities
        power_limit = (
            capabilities.battery_max_charge_kw
            if kind is ActionKind.GRID_CHARGE
            else capabilities.battery_max_discharge_kw
        )
        requested_power = min(intent.requested_power_kw, power_limit)
        spec = ActionSpec(
            interval_start=interval_start,
            interval_end=intent.expiry,
            source_run_id=run_id,
            kind=kind,
            requested_power_kw=requested_power,
            target_energy_kwh=(
                requested_power
                * (intent.expiry - now).total_seconds()
                / 3600.0
            ),
            cutoff_soc_pct=intent.cutoff_soc_pct,
            charge_mode=intent.charge_mode,
        )
        with self.store.session() as session:
            action, created = create_for_interval(session, spec)
        if not created:
            if continuation_from is not None:
                return {"result": "continuation_unavailable", "reason": "successor_already_claimed"}
            # A terminal row means this interval has already spent its one action.
            if ActionStatus(action.status) in {
                ActionStatus.COMPLETED,
                ActionStatus.CANCELLED,
                ActionStatus.FAILED,
                ActionStatus.ABORTED,
            }:
                return {"result": "interval_already_handled", "action_id": action.action_id}
        result = await self._start_action(
            action.action_id,
            self._intent_from_action(action),
            plan_age,
            now,
            lease_lost,
            continuation_from=continuation_from,
            continuation_mode=continuation_mode,
        )
        if continuation_from is not None:
            with self.store.session() as session:
                previous = session.get(BatteryActionRow, continuation_from.action_id)
                if previous is not None and previous.status == ActionStatus.COMPLETED.value:
                    continued = result.get("result") == "active"
                    record_outcome(
                        session, previous.action_id, phase="HANDOFF",
                        observed_state=(
                            "LOCAL_PV_EXPORT" if intent.pv_export else
                            "REMOTE_GRID_CHARGE" if intent.grid_charge else "REMOTE_EXPORT"
                        ) if continued else "SUPERSEDED",
                        physical={"verified": continued,
                                  "continued_remote": continued and not intent.pv_export,
                                  "continued_local_policy": continued and intent.pv_export,
                                  "local_restored": False, "successor_action_id": action.action_id},
                        reason="continued_to_next_slot",
                        error_code=None if continued else "continuation_failed",
                    )
        return result

    async def _finish_expired_action(
        self, action: BatteryActionRow, now: dt.datetime, lease_lost: asyncio.Event,
    ) -> dict[str, object]:
        pending = self._charge_source_mismatch
        if pending is not None and pending[0] == action.action_id:
            self._continuation_diagnostic(
                action, "continuation_rejected", "charge_source_unconfirmed",
            )
            return await self._restore_action(
                action.action_id, ActionStatus.COMPLETED, "interval_expired", lease_lost,
            )
        started = time.monotonic()
        deadline = started + max(0.0, (
            _aware(action.interval_end) + dt.timedelta(seconds=BOUNDARY_PLAN_GRACE_SECONDS) - now
        ).total_seconds())
        waited = self._planning_in_progress and self.settings.battery_actuation_live
        wait_blocker = None
        if waited:
            self._continuation_diagnostic(action, "continuation_wait", "planning_in_progress")
            while self._planning_in_progress and time.monotonic() < deadline:
                direction_enabled = (
                    self.settings.battery_control_grid_charge_enabled
                    if action.kind == ActionKind.GRID_CHARGE.value
                    else self.settings.battery_export_enabled
                )
                if (not self.settings.battery_actuation_live or lease_lost.is_set()
                        or self.capability_control_blockers or not direction_enabled):
                    wait_blocker = "continuation_authority_lost"
                    break
                checked_at = now + dt.timedelta(seconds=time.monotonic() - started)
                try:
                    async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                        watchdog_ok, _ = await self._watchdog_health(checked_at)
                except TimeoutError:
                    break
                if not watchdog_ok:
                    wait_blocker = "watchdog_unhealthy"
                    break
                result = await self._monitor_action(
                    action.action_id, checked_at, lease_lost, boundary_deadline=deadline,
                )
                if result.get("result") != "active":
                    return result
                if self._planning_in_progress:
                    await asyncio.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        now += dt.timedelta(seconds=time.monotonic() - started)
        if waited and time.monotonic() >= deadline:
            wait_blocker = "boundary_plan_grace_expired"
        if (self.settings.battery_actuation_live and not lease_lost.is_set()
                and not self._planning_in_progress and wait_blocker is None):
            result = await self._drive_battery_action(
                now, lease_lost, continuation_from=action,
            )
            with self.store.session() as session:
                previous = session.get(BatteryActionRow, action.action_id)
                if previous is not None and previous.status != ActionStatus.ACTIVE.value:
                    return result
            reason = str(result.get("reason", result["result"]))
        else:
            reason = wait_blocker or (
                "boundary_plan_grace_expired" if self._planning_in_progress else "lease_lost"
            )
        self._continuation_diagnostic(action, "continuation_rejected", reason)
        return await self._restore_action(
            action.action_id, ActionStatus.COMPLETED, "interval_expired", lease_lost,
        )

    def _continuation_diagnostic(self, action: BatteryActionRow, phase: str, reason: str) -> None:
        """Retain the decision-time plan, not just adjacent final action rows."""
        try:
            with self.store.session() as session:
                latest = session.scalar(select(Run).order_by(Run.ts.desc()).limit(1))
                timing = json.loads(latest.safety or "{}").get("plan_timing", {}) if latest else {}
                event = {
                    "phase": phase, "at": utcnow().isoformat(), "reason": reason,
                    "boundary": _aware(action.interval_end).isoformat(),
                    "source_run_id": action.source_run_id,
                    "latest_run_id": latest.run_id if latest else None,
                    "latest_run_status": latest.status if latest else None,
                    "latest_run_started_at": _aware(latest.ts).isoformat() if latest else None,
                    "published_at": timing.get("published_at"),
                    "planning_in_progress": self._planning_in_progress,
                    "grace_seconds": BOUNDARY_PLAN_GRACE_SECONDS,
                }
            self._control_diagnostic(action.action_id, event)
        except Exception:
            logger.exception("continuation diagnostic failed")

    async def _resume_action(
        self, action_id: str, now: dt.datetime, lease_lost: asyncio.Event
    ) -> dict[str, object]:
        with self.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            if action is None:
                return {"result": "action_missing"}
            status = ActionStatus(action.status)
        if (status in {ActionStatus.QUEUED, ActionStatus.ACTIVE}
                and action.kind == "GRID_CHARGE" and now < _aware(action.interval_end)):
            from .charge_strategy import charge_mode, charge_strategy_blocker

            selected = self._intent_from_action(action).charge_mode
            blocker = None
            if selected != charge_mode(self.settings):
                blocker = "charge_strategy_missing_or_changed"
            elif self.settings.battery_control_charge_strategy == "legacy_grid_first":
                blocker = charge_strategy_blocker(
                    self.settings, now, pv_kw=0.0, requested_kw=action.requested_power_kw
                )
            if blocker:
                if status is ActionStatus.QUEUED:
                    return self._cancel_queued_action(action_id, blocker)
                return await self._restore_action(
                    action_id, ActionStatus.CANCELLED, blocker, lease_lost
                )
        if status is ActionStatus.QUEUED:
            if now >= _aware(action.interval_end):
                return self._cancel_queued_action(action_id, "expired_before_start")
            intent = self._intent_from_action(action)
            with self.store.session() as session:
                latest = session.scalar(select(Run).order_by(Run.ts.desc()).limit(1))
            if (self._planning_in_progress or latest is None
                    or latest.run_id != action.source_run_id):
                return self._defer_unattempted_action(action_id, intent, ["source_plan_superseded"])
            if latest.status != "ok":
                return self._cancel_queued_action(action_id, "plan_not_ok")
            age = max(0.0, (now - _aware(latest.ts)).total_seconds())
            return await self._start_action(action_id, intent, age, now, lease_lost)
        if status in {ActionStatus.STARTING, ActionStatus.RESTORING_LOCAL}:
            return await self._restore_action(
                action_id, ActionStatus.ABORTED, "interrupted_transaction", lease_lost
            )
        if status is ActionStatus.RECOVERY_REQUIRED:
            desired = ActionStatus(action.restore_terminal_status or ActionStatus.FAILED.value)
            return await self._restore_action(
                action_id, desired, action.failure_reason or "recovery_retry", lease_lost
            )
        return await self._monitor_action(action_id, now, lease_lost)

    def _defer_unattempted_action(
        self, action_id: str, intent: BatteryControlIntent, blockers: list[str],
    ) -> dict[str, object]:
        # Release only a zero-attempt claim; the next cycle builds a fresh intent.
        reason = ",".join(blockers)
        with self.store.session() as session:
            if not release_unattempted_claim(session, action_id):
                return {"result": "action_claim_lost", "action_id": action_id}
            record_outcome(
                session, None, phase="DEFER", observed_state=None, reason=reason,
                physical={"interval_start": intent.interval_start.isoformat(),
                          "source_run_id": intent.source_run_id, "blockers": blockers,
                          "ha_writes": 0},
            )
        return {"result": "deferred", "reason": reason}

    async def _start_action(
        self,
        action_id: str,
        intent: BatteryControlIntent,
        plan_age: float,
        now: dt.datetime,
        lease_lost: asyncio.Event,
        *, continuation_from: BatteryActionRow | None = None,
        continuation_mode: str | None = None,
    ) -> dict[str, object]:
        from .control_store import ensure_controller_state
        from .sigenergy_control import SigenergyController

        started = time.monotonic()
        with self.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            target_energy_kwh = action.target_energy_kwh if action is not None else 0.0
        safety, evidence = await self._evaluate_battery_authorization(
            intent,
            now=now,
            interval_start=intent.interval_start,
            plan_age=plan_age,
            lease_held=True,
            shadow=False,
            source_run_id=intent.source_run_id,
        )
        checked_at = now + dt.timedelta(seconds=time.monotonic() - started)
        if lease_lost.is_set():
            return self._cancel_queued_action(action_id, "lease_lost_before_start")
        if checked_at >= intent.expiry:
            return self._cancel_queued_action(action_id, "expired_before_start")
        with self.store.session() as session:
            latest = session.scalar(select(Run).order_by(Run.ts.desc()).limit(1))
        if (
            self._planning_in_progress or latest is None
            or latest.run_id != intent.source_run_id
        ):
            return self._defer_unattempted_action(action_id, intent, ["source_plan_superseded"])
        if not safety.control_authorized:
            blockers = safety.control_blockers
            if "control_backoff_active" in blockers or (blockers and set(blockers) <= {
                "ev_control_transaction_in_progress",
                "ev_start_waiting_for_site_measurement",
                "ev_start_waiting_for_measured_load",
            }):
                return self._defer_unattempted_action(action_id, intent, blockers)
            with self.store.session() as session:
                record_authorization(
                    session,
                    action_id,
                    intent={
                        "kind": intent.kind,
                        "charge_mode": intent.charge_mode,
                        "requested_power_kw": intent.requested_power_kw,
                        "target_energy_kwh": target_energy_kwh,
                        "cutoff_soc_pct": intent.cutoff_soc_pct,
                        "expiry": intent.expiry.isoformat(),
                        "evidence": evidence,
                    },
                    allowed=False,
                    blockers=safety.control_blockers,
                )
            return self._cancel_queued_action(
                action_id, "control_blocked:" + ",".join(safety.control_blockers)
            )
        if latest.status != "ok":
            return self._cancel_queued_action(action_id, "source_plan_superseded")
        if plan_age + (checked_at - now).total_seconds() > (
            self.settings.battery_control_max_plan_age_seconds
        ):
            return self._cancel_queued_action(action_id, "plan_stale")
        with self.store.session() as session:
            if not transition(
                session,
                action_id,
                expected=ActionStatus.QUEUED,
                target=ActionStatus.STARTING,
                now=now,
            ):
                return {"result": "action_claim_lost", "action_id": action_id}
            if continuation_from is not None:
                # One commit closes the old slot and leaves STARTING as the owner
                # that existing shutdown/startup recovery can restore.
                old = session.get(BatteryActionRow, continuation_from.action_id)
                if old is None or not transition(
                    session, old.action_id, expected=ActionStatus.ACTIVE,
                    target=ActionStatus.COMPLETED, now=checked_at,
                    reason="continued_to_next_slot",
                ):
                    raise RuntimeError("continuation owner changed")
                boundary = _aware(old.interval_end)
                carried = 0.0
                if old.last_power_kw is not None and old.last_soc_pct is not None:
                    # Keep the existing sampled-power accounting approximation,
                    # partitioned at the slot boundary, not a billing estimate.
                    record_sample(session, old.action_id, ActionSample(
                        sampled_at=boundary, soc_pct=old.last_soc_pct, power_kw=old.last_power_kw,
                    ))
                    carried = max(0.0, old.last_power_kw) * (
                        checked_at - boundary
                    ).total_seconds() / 3600
                successor = session.get(BatteryActionRow, action_id)
                assert successor is not None
                successor.delivered_energy_kwh = carried
                successor.last_sample_at = checked_at
                successor.target_energy_kwh = carried + successor.requested_power_kw * (
                    intent.expiry - checked_at
                ).total_seconds() / 3600
                target_energy_kwh = successor.target_energy_kwh
                record_outcome(
                    session, old.action_id, phase="HANDOFF",
                    observed_state=("ENTERING_LOCAL_PV_EXPORT" if intent.pv_export
                                    else "ENTERING_REMOTE"),
                    physical={"verified": False, "continuation_pending": True,
                              "local_restored": False, "successor_action_id": action_id},
                    reason="continued_to_next_slot",
                )
            record_authorization(
                session,
                action_id,
                intent={
                    "kind": intent.kind,
                        "charge_mode": intent.charge_mode,
                    "requested_power_kw": intent.requested_power_kw,
                    "target_energy_kwh": target_energy_kwh,
                    "cutoff_soc_pct": intent.cutoff_soc_pct,
                    "expiry": intent.expiry.isoformat(),
                    "evidence": evidence,
                    "continued_from_action_id": (
                        continuation_from.action_id if continuation_from is not None else None
                    ),
                },
                allowed=True,
                blockers=[],
            )
            state = ensure_controller_state(session)
            state.state = "ENTERING_LOCAL_PV_EXPORT" if intent.pv_export else "ENTERING_REMOTE"
            state.updated_at = now
        if intent.grid_charge and self.settings.battery_control_charge_strategy == "pv_first":
            try:
                with self.store.diagnostic_session() as session:
                    record_pv_first_charge_context(
                        session, action_id, self.settings, self.effective_capabilities,
                        checked_at,
                    )
            except Exception:
                logger.exception("PV-first charge context diagnostic failed")
        try:
            async with HaClient(
                self.settings.ha_url,
                self.settings.ha_token,
                verify_ssl=self.settings.ha_verify_ssl,
            ) as ha:
                outcome = await SigenergyController(
                    ha, self.settings, capabilities=self.effective_capabilities,
                    on_event=lambda event: self._control_diagnostic(action_id, event),
                ).apply_intent(
                    intent,
                    previous_direction=intent.direction if continuation_from is not None
                    else ControlDirection.IDLE,
                    continuation_mode=continuation_mode,
                    cancel_event=lease_lost,
                )
        except Exception as exc:  # noqa: BLE001 - cleanup must run for every entry failure
            with self.store.session() as session:
                record_outcome(
                    session,
                    action_id,
                    phase="ENTRY",
                    observed_state="UNKNOWN",
                    physical={"verified": False, "failure_reason": type(exc).__name__},
                    reason="entry_exception",
                    error_code=f"entry_exception:{type(exc).__name__}",
                )
            return await self._restore_action(
                action_id,
                ActionStatus.FAILED,
                f"entry_exception:{type(exc).__name__}",
                lease_lost,
            )
        with self.store.session() as session:
            record_outcome(
                session,
                action_id,
                phase="ENTRY",
                observed_state=(
                    outcome.control.observed_state.value
                    if outcome.control.observed_state
                    else None
                ),
                physical={
                    "verified": outcome.control.physical_verified
                    and outcome.trigger_failure_reason is None
                    and outcome.control.failure_reason is None,
                    "command_verified": outcome.control.physical_verified
                    and outcome.trigger_failure_reason is None
                    and outcome.control.failure_reason is None,
                    "recovery_verified": outcome.verification.get("recovery_verified", False),
                    "entity_readback": outcome.control.entity_readback,
                    "commanded_power_kw": outcome.control.commanded_power_kw,
                    "verification": outcome.verification,
                    "phase_timings_ms": outcome.phase_timings_ms,
                },
                reason=outcome.trigger_failure_reason,
                error_code=outcome.trigger_failure_reason or outcome.control.failure_reason,
                latency_ms=outcome.control.latency_ms,
            )
        if outcome.trigger_failure_reason is not None:
            terminal = (
                ActionStatus.CANCELLED
                if outcome.trigger_failure_reason in {
                        "site_export_headroom_exhausted", "solar_now_sufficient",
                        "pv_first_outside_verified_region", "solar_possible_legacy_blocked",
                        "continuation_mode_changed",
                        "site_import_headroom_exhausted",
                        "live_grid_charge_below_actionable_meter_effect",
                        "live_export_below_actionable_meter_effect",
                }
                else ActionStatus.FAILED
            )
            return await self._restore_action(
                action_id,
                terminal,
                outcome.trigger_failure_reason,
                asyncio.Event(),
                recovery=outcome if outcome.verification.get("recovery_verified") is True else None,
            )
        if outcome.control.failure_reason is not None:
            terminal = (
                ActionStatus.FAILED
                if outcome.control.physical_verified
                else ActionStatus.FAILED
            )
            return await self._restore_action(
                action_id,
                terminal,
                outcome.trigger_failure_reason or outcome.control.failure_reason,
                lease_lost,
            )
        checked_at = now + dt.timedelta(seconds=time.monotonic() - started)
        if lease_lost.is_set():
            return await self._restore_action(
                action_id, ActionStatus.FAILED, "lease_lost_after_entry", asyncio.Event()
            )
        if checked_at >= intent.expiry:
            return await self._restore_action(
                action_id, ActionStatus.COMPLETED, "interval_expired", lease_lost
            )
        with self.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            if action is not None and intent.pv_export:
                ceiling = outcome.verification["charge_ceiling_pct"]
                assert isinstance(ceiling, (int, float))
                action.cutoff_soc_pct = ceiling
                metadata = json.loads(action.intent_json or "{}")
                metadata["cutoff_soc_pct"] = action.cutoff_soc_pct
                metadata["policy"] = "native_msc_charge_ceiling"
                action.intent_json = json.dumps(metadata)
            commanded_power = outcome.control.commanded_power_kw
            if action is not None and commanded_power is not None:
                action.requested_power_kw = min(action.requested_power_kw, commanded_power)
                remaining_from = (_aware(action.last_sample_at)
                                  if continuation_from is not None and action.last_sample_at
                                  else checked_at)
                action.target_energy_kwh = min(
                    action.target_energy_kwh,
                    (action.delivered_energy_kwh if continuation_from is not None else 0.0)
                    + action.requested_power_kw
                    * (intent.expiry - remaining_from).total_seconds() / 3600.0,
                )
            transition(
                session,
                action_id,
                expected=ActionStatus.STARTING,
                target=ActionStatus.ACTIVE,
                now=utcnow(),
            )
            state = ensure_controller_state(session)
            state.state = (
                "LOCAL_PV_EXPORT" if intent.pv_export else
                "REMOTE_GRID_CHARGE" if intent.grid_charge else "REMOTE_EXPORT"
            )
            state.updated_at = utcnow()
        try:
            with self.store.diagnostic_session() as session:
                record_response_readmission(session, action_id)
        except Exception:
            logger.exception("response re-admission diagnostic failed")
        kind = ("PV surplus export" if intent.pv_export else
                "Grid import" if intent.grid_charge else "Battery export")
        with self.store.session() as session:
            period = session.get(BatteryNotificationPeriod, "current")
        if period is not None and (
            period.kind != intent.kind
            or (
                period.action_id != action_id
                and _aware(period.interval_end) != intent.interval_start
            )
        ):
            await self._finish_battery_notification(now, "plan changed")
        message = start_notification_period(
            self.store, self.settings, action_id=action_id,
            power_kw=outcome.control.commanded_power_kw, now=now,
        )
        if message is not None:
            await send_battery_notification(
                self.settings,
                title=f"PvOpti: {kind} planned",
                message=message,
                tags="battery,arrow_up" if intent.grid_charge else "battery,arrow_down",
            )
        return {"result": "active", "action_id": action_id}

    async def _monitor_action(
        self, action_id: str, now: dt.datetime, lease_lost: asyncio.Event,
        *, boundary_deadline: float | None = None,
    ) -> dict[str, object]:
        with self.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            if action is None:
                return {"result": "action_missing"}
            kind = ActionKind(action.kind)
            interval_end = _aware(action.interval_end)
        if lease_lost.is_set():
            return await self._restore_action(
                action_id, ActionStatus.FAILED, "lease_lost_during_monitor", asyncio.Event()
            )
        if now >= interval_end and boundary_deadline is None:
            return await self._finish_expired_action(action, now, lease_lost)
        pending = self._charge_source_mismatch
        mismatch_at = pending[1] if pending is not None and pending[0] == action_id else None
        confirmation_end = None
        read_deadline = boundary_deadline
        if mismatch_at is not None:
            cadence = max(1, int(self.settings.battery_control_cadence_seconds))
            confirmation_end = min(interval_end, mismatch_at + dt.timedelta(
                seconds=cadence + MONITOR_SCHEDULING_SLACK_SECONDS,
            ))
            read_deadline = time.monotonic() + (confirmation_end - utcnow()).total_seconds()
        try:
            async with HaClient(
                self.settings.ha_url,
                self.settings.ha_token,
                verify_ssl=self.settings.ha_verify_ssl,
            ) as ha:
                async with asyncio.timeout(
                    max(0.0, read_deadline - time.monotonic())
                    if read_deadline is not None else None
                ):
                    states = await ha.get_states(
                        self._pv_export_entities() if kind is ActionKind.PV_EXPORT else
                        [
                            ENTITY_BATTERY_POWER,
                            ENTITY_CONSUMED_POWER,
                            ENTITY_GRID_IMPORT_POWER,
                            ENTITY_GRID_EXPORT_POWER,
                            ENTITY_PV_POWER,
                            ENTITY_SOC,
                            ENTITY_EMS_MODE,
                            self.settings.battery_control_remote_ems_switch_entity,
                            self.settings.battery_control_mode_select_entity,
                            *limit_entities(self.settings),
                            *([self.settings.battery_control_backup_soc_entity]
                              if self.settings.battery_control_backup_soc_entity else []),
                        ]
                    )
        except TimeoutError:
            if mismatch_at is not None:
                if lease_lost.is_set():
                    return await self._restore_action(
                        action_id, ActionStatus.FAILED, "lease_lost_during_monitor",
                        asyncio.Event(),
                    )
                if utcnow() >= interval_end:
                    return await self._finish_expired_action(action, utcnow(), lease_lost)
                return await self._restore_action(
                    action_id, ActionStatus.FAILED, "charge_source_inconsistent", lease_lost,
                )
            if boundary_deadline is not None:
                self._continuation_diagnostic(
                    action, "continuation_rejected", "boundary_plan_grace_expired",
                )
                return await self._restore_action(
                    action_id, ActionStatus.COMPLETED, "interval_expired", lease_lost,
                )
            return await self._restore_action(
                action_id, ActionStatus.FAILED, "monitor_unavailable:TimeoutError", lease_lost,
            )
        except Exception as exc:  # noqa: BLE001
            return await self._restore_action(
                action_id,
                ActionStatus.FAILED,
                f"monitor_unavailable:{type(exc).__name__}",
                lease_lost,
            )
        # The cycle's `now` predates lease/database work, not just this HA read.
        # Compare source times against the actual completed acquisition time.
        checked_at = utcnow()
        if lease_lost.is_set():
            return await self._restore_action(
                action_id, ActionStatus.FAILED, "lease_lost_during_monitor", asyncio.Event()
            )
        if checked_at >= interval_end and boundary_deadline is None:
            return await self._finish_expired_action(action, checked_at, lease_lost)

        if kind is ActionKind.PV_EXPORT:
            return await self._monitor_pv_export(action, states, checked_at, lease_lost)

        requested_power_kw = action.requested_power_kw
        cutoff_soc_pct = action.cutoff_soc_pct
        snapshot = {
            **power_snapshot(states, self.settings, checked_at),
            "requested_power_kw": requested_power_kw, "cutoff_soc_pct": cutoff_soc_pct,
        }
        if kind is ActionKind.GRID_CHARGE and (
            self.settings.battery_control_charge_strategy == "pv_first"
        ):
            try:
                snapshot["pv_first_charge"] = pv_first_charge_observation(
                    snapshot, self.settings, requested_power_kw,
                )
            except Exception:
                logger.exception("PV-first charge observation diagnostic failed")

        def capture_incident(reason: str) -> None:
            try:
                with self.store.diagnostic_session() as session:
                    record_response_incident(session, action_id, reason, snapshot)
            except Exception:
                logger.exception("response incident diagnostic failed")

        async def reject(reason: str, terminal: ActionStatus = ActionStatus.FAILED):
            # Early guards used to return before the ordinary MONITOR record.
            # Diagnostic failure must never interrupt restoration.
            if terminal is ActionStatus.FAILED:
                capture_incident(reason)
            try:
                with self.store.diagnostic_session() as session:
                    record_outcome(
                        session, action_id, phase="MONITOR", observed_state="REJECTED",
                        physical={"snapshot": snapshot}, reason=reason,
                        error_code=reason if terminal is ActionStatus.FAILED else None,
                    )
            except Exception:
                logger.exception("monitor rejection diagnostic failed")
            return await self._restore_action(action_id, terminal, reason, lease_lost)
        batt = _float_state(states.get(ENTITY_BATTERY_POWER))
        grid_import = _float_state(states.get(ENTITY_GRID_IMPORT_POWER))
        grid_export = _float_state(states.get(ENTITY_GRID_EXPORT_POWER))
        pv = _float_state(states.get(ENTITY_PV_POWER))
        soc = _float_state(states.get(ENTITY_SOC))
        ems = states.get(ENTITY_EMS_MODE)
        remote = states.get(self.settings.battery_control_remote_ems_switch_entity)
        mode = states.get(self.settings.battery_control_mode_select_entity)
        expected_modes = (
            {self._intent_from_action(action).charge_mode}
            if kind is ActionKind.GRID_CHARGE
            else {
                self.settings.battery_control_export_command_mode,
                self.settings.battery_control_export_pv_command_mode,
            }
        )
        required_states = [
            states.get(ENTITY_BATTERY_POWER),
            states.get(ENTITY_GRID_IMPORT_POWER),
            states.get(ENTITY_GRID_EXPORT_POWER),
            states.get(ENTITY_SOC),
            states.get(ENTITY_EMS_MODE),
            remote,
            mode,
        ]
        if any(state is None for state in required_states):
            return await reject("monitor_telemetry_missing")
        if batt is None or grid_import is None or grid_export is None or soc is None:
            return await reject("monitor_telemetry_invalid")
        if self.settings.battery_control_backup_soc_entity:
            from .battery_reserve import reserve_observation

            reserve = reserve_observation(
                states.get(self.settings.battery_control_backup_soc_entity),
                self.settings, checked_at,
            )
            if not reserve["verified"]:
                return await reject(str(reserve["reason"]))
        battery_state = states.get(ENTITY_BATTERY_POWER)
        grid_export_state = states.get(ENTITY_GRID_EXPORT_POWER)
        pv_state = states.get(ENTITY_PV_POWER)
        if battery_state is not None and _state_age_seconds(
            battery_state, checked_at, use_last_reported=True
        ) > self.settings.battery_control_max_telemetry_age_seconds:
            return await reject("monitor_telemetry_stale")
        soc_state = states.get(ENTITY_SOC)
        soc_margin = (
            action.cutoff_soc_pct
            - self.settings.battery_control_charge_cutoff_margin_pct
            - soc
            if kind is ActionKind.GRID_CHARGE
            else soc
            - action.cutoff_soc_pct
            - self.settings.battery_control_discharge_cutoff_margin_pct
        )
        if (
            soc_state is not None
            and _state_age_seconds(soc_state, checked_at, use_last_reported=True)
            > self.settings.battery_control_max_soc_age_seconds
            and soc_margin < self.settings.battery_control_stale_soc_headroom_pct
        ):
            return await reject("monitor_soc_stale")
        if (
            remote is None
            or remote.state != "on"
            or ems is None
            or ems.state != "Remote EMS"
            or mode is None
            or mode.state not in expected_modes
        ):
            return await reject("controller_state_changed")
        relevant_power = max(0.0, batt if kind is ActionKind.GRID_CHARGE else -batt)
        charge_done = kind is ActionKind.GRID_CHARGE and soc >= (
            action.cutoff_soc_pct - self.settings.battery_control_charge_cutoff_margin_pct
        )
        export_done = kind is ActionKind.EXPORT and soc <= (
            action.cutoff_soc_pct + self.settings.battery_control_discharge_cutoff_margin_pct
        )
        if (
            charge_done
            or export_done
            or (boundary_deadline is None
                and action.delivered_energy_kwh + 1e-6 >= action.target_energy_kwh)
        ):
            reason = (
                "charge_soc_cutoff"
                if charge_done
                else "export_soc_cutoff"
                if export_done
                else "target_energy_reached"
            )
            return await self._restore_action(
                action_id, ActionStatus.COMPLETED, reason, lease_lost
            )
        deadband = self.settings.battery_control_deadband_kw
        meter_effect = self.settings.battery_control_min_actionable_meter_effect_kw
        capabilities = self.effective_capabilities
        battery_effect_missing = relevant_power < deadband
        meter_effect_missing = (
            grid_import < meter_effect
            if kind is ActionKind.GRID_CHARGE
            else grid_export < meter_effect
        )
        opposite_grid_flow = (
            grid_export > deadband
            if kind is ActionKind.GRID_CHARGE
            else grid_import > deadband
        )
        site_limit_exceeded = (
            grid_import > capabilities.grid_import_limit_kw
            if kind is ActionKind.GRID_CHARGE
            else grid_export > capabilities.grid_export_limit_kw
        )
        pv_export_mode = (
            kind is ActionKind.EXPORT
            and mode is not None
            and mode.state == self.settings.battery_control_export_pv_command_mode
        )
        grid_telemetry_fresh = (
            states.get(ENTITY_GRID_IMPORT_POWER) is not None
            and grid_export_state is not None
            # HA may not update an unchanged zero on the unused grid direction.
            and (
                grid_import <= deadband
                or _state_age_seconds(states[ENTITY_GRID_IMPORT_POWER], checked_at,
                                      use_last_reported=True)
                <= self.settings.battery_control_max_telemetry_age_seconds
            )
            and (
                grid_export <= deadband
                or _state_age_seconds(grid_export_state, checked_at, use_last_reported=True)
                <= self.settings.battery_control_max_telemetry_age_seconds
            )
        )
        charge_source_grace_pending = False
        charge_source_confirmed = False
        if kind is ActionKind.GRID_CHARGE:
            from .charge_strategy import charge_observation_reason, charge_strategy_blocker

            load_state = states.get(ENTITY_CONSUMED_POWER)
            load = _float_state(load_state)
            # HA can report unchanged powers without changing last_updated.
            # Only independently dark legacy operation may accept unreported zero PV;
            # fresh load evidence remains mandatory even in that narrow exception.
            pinned_dark_pv = (
                self.settings.battery_control_charge_strategy == "legacy_grid_first"
                and pv == 0.0
                and charge_strategy_blocker(
                    self.settings, checked_at, pv_kw=pv,
                    requested_kw=action.requested_power_kw,
                ) is None
            )
            fresh_sources = all(
                state is not None and _state_age_seconds(
                    state, checked_at, use_last_reported=True
                ) <= self.settings.battery_control_max_telemetry_age_seconds
                for state in (
                    load_state,
                    *([] if pinned_dark_pv else [pv_state]),
                    *([states.get(ENTITY_GRID_IMPORT_POWER), grid_export_state]
                      if self.settings.battery_control_charge_strategy == "pv_first" else []),
                )
            )
            if not fresh_sources or load is None or pv is None:
                return await reject("charge_sources_stale_or_missing")
            charge_reason = charge_observation_reason(
                settings=self.settings, requested_kw=action.requested_power_kw,
                battery_kw=batt, load_kw=load, pv_kw=pv, grid_import_kw=grid_import,
                grid_export_kw=grid_export, site_limit_kw=capabilities.grid_import_limit_kw,
            )
            strategy_reason = None
            if charge_reason in {None, "charge_source_inconsistent"}:
                strategy_reason = charge_strategy_blocker(
                    self.settings, checked_at, pv_kw=pv, requested_kw=action.requested_power_kw,
                )
            if self.settings.battery_control_charge_strategy == "pv_first":
                report_times = [
                    _aware(at)
                    for state in (
                        battery_state, load_state, pv_state,
                        states.get(ENTITY_GRID_IMPORT_POWER), grid_export_state,
                    )
                    if state is not None
                    and (at := state.last_reported or state.last_updated) is not None
                ]
                if mismatch_at is not None and charge_reason in {None, "solar_now_sufficient"}:
                    charge_source_confirmed = (
                        len(report_times) == 5
                        and all(mismatch_at < at <= checked_at for at in report_times)
                        and confirmation_end is not None
                        and checked_at <= confirmation_end
                    )
                    if charge_source_confirmed:
                        self._charge_source_mismatch = None
                    else:
                        charge_reason = "charge_source_inconsistent"
                elif (
                    charge_reason == "charge_source_inconsistent"
                    and mismatch_at is None
                    and boundary_deadline is None
                    and not battery_effect_missing
                    and not meter_effect_missing
                    and len(report_times) == 5
                    and all(at <= checked_at for at in report_times)
                    and strategy_reason is None
                ):
                    self._charge_source_mismatch = (action_id, checked_at)
                    charge_source_grace_pending = True
                    charge_reason = None
            if charge_reason is None:
                charge_reason = strategy_reason
            if charge_reason:
                # One durable action per interval prevents solar-driven re-entry/flapping.
                economic_exit = charge_reason in {
                    "solar_now_sufficient", "pv_first_outside_verified_region",
                    "solar_possible_legacy_blocked",
                }
                return await reject(
                    charge_reason, ActionStatus.CANCELLED if economic_exit else ActionStatus.FAILED,
                )
            # A verified charge can lose its useful response near full. Stop the
            # slot, without claiming it reached the target or diagnosing the BMS.
            max_power_age = self.settings.battery_control_max_telemetry_age_seconds
            if (
                NEAR_FULL_SOC_PCT <= soc <= 100.0
                and battery_effect_missing and meter_effect_missing
                and all(
                    state is not None
                    and (report_at := state.last_reported or state.last_updated) is not None
                    and 0 <= (checked_at - _aware(report_at)).total_seconds() <= max_age
                    for state, max_age in (
                        (soc_state, self.settings.battery_control_max_soc_age_seconds),
                        (battery_state, max_power_age),
                        (states[ENTITY_GRID_IMPORT_POWER], max_power_age),
                        (grid_export_state, max_power_age),
                    )
                )
            ):
                return await reject("charge_near_full_response_ended", ActionStatus.CANCELLED)
        saturation_telemetry_fresh = (
            grid_export_state is not None
            and pv_state is not None
            and _state_age_seconds(grid_export_state, checked_at, use_last_reported=True)
            <= self.settings.battery_control_max_telemetry_age_seconds
            and _state_age_seconds(pv_state, checked_at, use_last_reported=True)
            <= self.settings.battery_control_max_telemetry_age_seconds
        )
        pv_saturation = (
            pv_export_mode
            and pv is not None
            and saturation_telemetry_fresh
            and pv > self.settings.battery_control_export_pv_threshold_kw
            and battery_effect_missing
            and not opposite_grid_flow
            and not site_limit_exceeded
            and (
                capabilities.grid_export_limit_kw - grid_export <= deadband
                or capabilities.inverter_ac_limit_kw - pv <= deadband
            )
        )
        export_response_lost = (
            kind is ActionKind.EXPORT
            and relevant_power < max(deadband, requested_power_kw * 0.5)
            and (meter_effect_missing or opposite_grid_flow)
            and not pv_saturation
            and not site_limit_exceeded
        )
        if export_response_lost and grid_telemetry_fresh:
            return await reject("export_command_response_lost")
        export_absorbed_by_load = (
            kind is ActionKind.EXPORT
            and not export_response_lost
            and not battery_effect_missing
            and meter_effect_missing
            and grid_telemetry_fresh
            and not site_limit_exceeded
            and grid_import <= capabilities.grid_import_limit_kw
            and (not pv_export_mode or saturation_telemetry_fresh)
        )
        flow_invalid = (
            not grid_telemetry_fresh
            or (pv_export_mode and (pv is None or not saturation_telemetry_fresh))
            or battery_effect_missing
            or meter_effect_missing
            or opposite_grid_flow
            or site_limit_exceeded
        )
        marginal_battery_effect = (
            relevant_power > 0 and relevant_power >= deadband - 0.02
        )
        economic_exit = pv_saturation or export_absorbed_by_load or (
            flow_invalid and grid_telemetry_fresh
            and (not pv_export_mode or saturation_telemetry_fresh)
            and not opposite_grid_flow and not site_limit_exceeded
            and (not battery_effect_missing or marginal_battery_effect)
        )
        marginal_effect = (
            economic_exit and not pv_saturation and not opposite_grid_flow
            and marginal_battery_effect
            and (grid_import if kind is ActionKind.GRID_CHARGE else grid_export)
            >= meter_effect - 0.05
        )
        economic_grace_pending = False
        if marginal_effect:
            source = states[ENTITY_BATTERY_POWER if battery_effect_missing else (
                ENTITY_GRID_IMPORT_POWER if kind is ActionKind.GRID_CHARGE
                else ENTITY_GRID_EXPORT_POWER
            )]
            assert source is not None
            timestamp = source.last_reported or source.last_updated
            assert timestamp is not None  # Freshness was established above.
            source_at = _aware(timestamp)
            previous = self._battery_economic_shortfall
            if previous is None or previous[0] != action_id:
                previous = (action_id, source_at, checked_at)
                self._battery_economic_shortfall = previous
            # Two distinct reports, or at most 60 s waiting for the second one.
            economic_grace_pending = (
                source_at <= previous[1] and (checked_at - previous[2]).total_seconds() < 60
            )
        else:
            self._battery_economic_shortfall = None
        monitor_reason = (
            "economic_effect_grace"
            if economic_grace_pending
            else "site_export_headroom_exhausted"
            if pv_saturation
            else "export_absorbed_by_site_load"
            if export_absorbed_by_load
            else "economic_effect_below_minimum"
            if economic_exit
            else "monitor_grid_flow_invalid"
            if flow_invalid
            else "charge_source_confirmation_pending"
            if charge_source_grace_pending
            else "charge_source_confirmed"
            if charge_source_confirmed
            else "active_monitor_ok"
        )
        if flow_invalid and not economic_exit:
            capture_incident(monitor_reason)
        with self.store.session() as session:
            record_outcome(
                session,
                action_id,
                phase="MONITOR",
                observed_state=(
                    "REMOTE_GRID_CHARGE"
                    if kind is ActionKind.GRID_CHARGE
                    else "REMOTE_EXPORT"
                ),
                physical={
                    "snapshot": {
                        **snapshot,
                        "sampled_at": checked_at.isoformat(),
                        "battery_power_kw": batt,
                        "requested_power_kw": requested_power_kw,
                        "load_kw": _float_state(states.get(ENTITY_CONSUMED_POWER)),
                        "backup_soc_pct": _float_state(states.get(
                            self.settings.battery_control_backup_soc_entity)),
                        "grid_import_kw": grid_import,
                        "grid_export_kw": grid_export,
                        "pv_power_kw": pv,
                        "soc_pct": soc,
                        "ems_mode": ems.state if ems is not None else None,
                        "remote_ems_switch": remote.state if remote is not None else None,
                        "command_mode": mode.state if mode is not None else None,
                    },
                    "predicate": {
                        "kind": kind.value,
                        "relevant_battery_power_kw": relevant_power,
                        "deadband_kw": deadband,
                        "minimum_meter_effect_kw": meter_effect,
                        "site_limit_kw": (
                            capabilities.grid_import_limit_kw
                            if kind is ActionKind.GRID_CHARGE
                            else capabilities.grid_export_limit_kw
                        ),
                        "battery_effect_missing": battery_effect_missing,
                        "meter_effect_missing": meter_effect_missing,
                        "opposite_grid_flow": opposite_grid_flow,
                        "site_limit_exceeded": site_limit_exceeded,
                        "pv_export_mode": pv_export_mode,
                        "saturation_telemetry_fresh": saturation_telemetry_fresh,
                        "pv_saturation": pv_saturation,
                        "export_absorbed_by_load": export_absorbed_by_load,
                        "grid_telemetry_fresh": grid_telemetry_fresh,
                        "flow_invalid": flow_invalid,
                        "economic_exit": economic_exit,
                        "economic_grace_pending": economic_grace_pending,
                        "unsafe_grid_flow": flow_invalid and not economic_exit,
                    },
                },
                reason=monitor_reason,
                error_code=(
                    "monitor_grid_flow_invalid"
                    if flow_invalid and not economic_exit
                    else None
                ),
            )
        if economic_exit and not economic_grace_pending:
            return await self._restore_action(
                action_id,
                ActionStatus.CANCELLED,
                monitor_reason,
                lease_lost,
            )
        if flow_invalid and not economic_grace_pending:
            return await self._restore_action(
                action_id, ActionStatus.FAILED, "monitor_grid_flow_invalid", lease_lost
            )
        with self.store.session() as session:
            action = record_sample(
                session,
                action_id,
                ActionSample(sampled_at=min(checked_at, interval_end),
                             soc_pct=soc, power_kw=relevant_power),
            )
            delivered = action.delivered_energy_kwh
            target = action.target_energy_kwh
            cutoff = action.cutoff_soc_pct
        completion_reason: str | None = None
        if boundary_deadline is None and delivered + 1e-6 >= target:
            completion_reason = "target_energy_reached"
        elif kind is ActionKind.GRID_CHARGE and soc >= (
            cutoff - self.settings.battery_control_charge_cutoff_margin_pct
        ):
            completion_reason = "charge_soc_cutoff"
        elif kind is ActionKind.EXPORT and soc <= (
            cutoff + self.settings.battery_control_discharge_cutoff_margin_pct
        ):
            completion_reason = "export_soc_cutoff"
        if completion_reason is not None:
            return await self._restore_action(
                action_id, ActionStatus.COMPLETED, completion_reason, lease_lost
            )
        return {
            "result": "active",
            "action_id": action_id,
            "delivered_energy_kwh": delivered,
            "target_energy_kwh": target,
        }

    def _cancel_queued_action(self, action_id: str, reason: str) -> dict[str, object]:
        """Cancel before entry without writing to an already-local inverter."""
        with self.store.session() as session:
            transitioned = transition(
                session,
                action_id,
                expected=ActionStatus.QUEUED,
                target=ActionStatus.CANCELLED,
                reason=reason,
            )
            if transitioned:
                record_outcome(
                    session,
                    action_id,
                    phase="CANCEL",
                    observed_state="LOCAL_MSC",
                    physical={"verified": False, "ha_writes": 0},
                    reason=reason,
                    error_code=reason,
                )
        return {"result": "cancelled", "action_id": action_id, "reason": reason}

    async def _restore_action(
        self,
        action_id: str,
        terminal_status: ActionStatus,
        reason: str,
        lease_lost: asyncio.Event,
        *, recovery: SigenergyControlResult | None = None,
    ) -> dict[str, object]:
        from .control_store import ensure_controller_state
        from .sigenergy_control import SigenergyController

        pending = self._charge_source_mismatch
        if pending is not None and pending[0] == action_id:
            self._charge_source_mismatch = None
        with self.store.session() as session:
            action = session.get(BatteryActionRow, action_id)
            if action is None:
                return {"result": "action_missing"}
            status = ActionStatus(action.status)
            if status is not ActionStatus.RESTORING_LOCAL:
                transition(
                    session,
                    action_id,
                    expected=status,
                    target=ActionStatus.RESTORING_LOCAL,
                    reason=reason,
                    failure_reason=(reason if terminal_status is ActionStatus.FAILED else None),
                    restore_terminal_status=terminal_status,
                )
            state = ensure_controller_state(session)
            state.state = "RESTORING_LOCAL"
            state.updated_at = utcnow()
        verified = False
        physical: dict[str, object] = {"verified": False}
        try:
            if recovery is not None and recovery.control.physical_verified:
                # The same serialized entry transaction already restored locally.
                # Retain its evidence without repeating OFF/limits/three reports.
                outcome = recovery
            else:
                async with HaClient(
                    self.settings.ha_url,
                    self.settings.ha_token,
                    verify_ssl=self.settings.ha_verify_ssl,
                ) as ha:
                    outcome = await SigenergyController(
                        ha, self.settings, capabilities=self.effective_capabilities,
                        on_event=lambda event: self._control_diagnostic(action_id, event),
                    ).fallback(
                        reason, command_id=action_id, cancel_event=lease_lost,
                        **({"verify_charge_ceiling": True}
                           if action.kind == ActionKind.PV_EXPORT.value else {}),
                    )
            verified = bool(outcome.control.physical_verified)
            physical = {
                "verified": verified,
                "entity_readback": outcome.control.entity_readback,
                "failure_reason": outcome.control.failure_reason,
                "verification": outcome.verification,
                "phase_timings_ms": outcome.phase_timings_ms,
                "latency_ms": outcome.control.latency_ms,
            }
        except Exception as exc:  # noqa: BLE001
            physical["failure_reason"] = f"restore_exception:{type(exc).__name__}"
        latency = physical.get("latency_ms")
        with self.store.session() as session:
            target = terminal_status if verified else ActionStatus.RECOVERY_REQUIRED
            transition(
                session,
                action_id,
                expected=ActionStatus.RESTORING_LOCAL,
                target=target,
                failure_reason=None if verified else str(physical.get("failure_reason")),
            )
            record_outcome(
                session,
                action_id,
                phase="RESTORE",
                observed_state="LOCAL_MSC" if verified else "RECOVERY_REQUIRED",
                physical=physical,
                reason=reason,
                error_code=None if verified else "local_restore_unverified",
                latency_ms=float(latency) if isinstance(latency, (float, int)) else None,
            )
            state = ensure_controller_state(session)
            state.state = "LOCAL_MSC" if verified else "RECOVERY_REQUIRED"
            state.last_fallback_at = utcnow()
            state.last_fallback_verified = verified
            if verified and terminal_status is ActionStatus.FAILED:
                state.lockout_reason = reason
                state.lockout_until = utcnow() + dt.timedelta(
                    seconds=self.settings.battery_control_lockout_duration_seconds
                )
            elif verified:
                state.lockout_reason = None
                state.lockout_until = None
            state.updated_at = utcnow()
        early_finish = None
        with self.store.session() as session:
            period = session.get(BatteryNotificationPeriod, "current")
            has_next_slot = False
            if period is not None and reason == "target_energy_reached":
                latest_run = session.scalar(select(Run).order_by(Run.ts.desc()).limit(1))
                if latest_run is None:
                    has_next_slot = _aware(period.planned_end) > _aware(period.interval_end)
                elif latest_run.status == "ok":
                    next_step = session.get(
                        PlanStep, (latest_run.run_id, period.interval_end)
                    )
                    has_next_slot = bool(
                        next_step is not None
                        and next_step.planner_mode == period.kind
                        and next_step.dt_hours > 0
                        and next_step.commanded_battery_kwh / next_step.dt_hours
                        >= self.settings.battery_control_min_command_kw
                    )
        # A slot energy target is a normal handoff if the current plan continues,
        # including when replanning has extended the originally announced period.
        slot_handoff = reason == "interval_expired" or (
            reason == "target_energy_reached" and has_next_slot
        )
        if verified and not slot_handoff:
            early_finish = finish_notification_period(
                self.store, self.settings, now=utcnow(), reason=reason
            )
        if verified and terminal_status is ActionStatus.FAILED:
            await send_battery_notification(
                self.settings,
                title="PvOpti: battery control lockout",
                message=(
                    f"Battery control locked out after {reason}. "
                    "Local Maximum Self Consumption was restored."
                    + (f" {early_finish}" if early_finish else "")
                ),
                tags="battery,rotating_light",
            )
        elif early_finish:
            await send_battery_notification(
                self.settings, title="PvOpti: Battery export ended early",
                message=early_finish, tags="battery,arrow_down",
            )
        return {
            "result": target.value.lower(),
            "action_id": action_id,
            "verified_local": verified,
            "reason": reason,
        }

    async def _finish_battery_notification(self, now: dt.datetime, reason: str) -> None:
        message = finish_notification_period(
            self.store, self.settings, now=now, reason=reason
        )
        if message:
            await send_battery_notification(
                self.settings, title="PvOpti: Battery export ended early",
                message=message, tags="battery,arrow_down",
            )

    def _pv_export_entities(self) -> list[str]:
        from .pv_export import observation_entities

        return observation_entities(self.settings)

    async def _monitor_pv_export(
        self, action: BatteryActionRow, states, now: dt.datetime, lease_lost: asyncio.Event,
    ) -> dict[str, object]:
        from .pv_export import observe

        reason, evidence = observe(
            states, settings=self.settings, capabilities=self.effective_capabilities,
            cutoff=action.cutoff_soc_pct, now=now,
        )
        if not self.settings.battery_actuation_live or not self.settings.battery_export_enabled:
            reason = "pv_export_disabled"
        elif self.capability_control_blockers:
            reason = "pv_export_capability_changed"
        warnings = evidence.get("warnings", [])
        with self.store.session() as session:
            record_outcome(
                session, action.action_id, phase="MONITOR", observed_state="LOCAL_PV_EXPORT",
                physical={"snapshot": evidence, "policy": "native_msc_charge_ceiling",
                          "no_fixed_export_target": True},
                reason=reason or ("pv_export_ineffective_selling" if warnings
                                  else "pv_export_native_monitor_ok"), error_code=reason,
            )
            if reason is None:
                # No commanded battery energy is delivered by this policy. Grid
                # observations remain in evidence; settlement remains Pstryk-only.
                soc = evidence["soc_pct"]
                assert isinstance(soc, (int, float))
                record_sample(session, action.action_id, ActionSample(
                    sampled_at=min(now, _aware(action.interval_end)),
                    soc_pct=soc, power_kw=0.0,
                ))
        if reason:
            logger.warning("PV surplus export restoring: %s; observation=%s", reason, evidence)
            return await self._restore_action(
                action.action_id, ActionStatus.FAILED, reason, lease_lost,
            )
        if warnings:
            logger.warning("PV surplus export continuing with warnings: action_id=%s; warnings=%s",
                           action.action_id, warnings)
        return {"result": "active", "action_id": action.action_id}

    def _intent_from_action(self, action: BatteryActionRow) -> BatteryControlIntent:
        kind = ActionKind(action.kind)
        # Corrupt or pre-strategy metadata grants no charge-mode authority. Resume
        # then cancels queued actions or runs the normal OFF-only restore for active ones.
        try:
            metadata = json.loads(action.intent_json or "{}")
        except (ValueError, TypeError):
            metadata = {}
        selected_mode = metadata.get("charge_mode") if isinstance(metadata, dict) else None
        if not isinstance(selected_mode, str):
            selected_mode = None
        return BatteryControlIntent(
            charge_mode=selected_mode,
            source_run_id=action.source_run_id,
            interval_start=_aware(action.interval_start),
            direction=(
                ControlDirection.PV_EXPORT if kind is ActionKind.PV_EXPORT
                else ControlDirection.CHARGE
                if kind is ActionKind.GRID_CHARGE
                else ControlDirection.DISCHARGE
            ),
            requested_power_kw=action.requested_power_kw,
            cutoff_soc_pct=action.cutoff_soc_pct,
            expiry=_aware(action.interval_end),
            grid_charge=kind is ActionKind.GRID_CHARGE,
            export=kind is ActionKind.EXPORT,
            expected_grid_direction=(None if kind is ActionKind.PV_EXPORT else
                                     "import" if kind is ActionKind.GRID_CHARGE else "export"),
            expected_grid_kw_min=0.0,
            expected_grid_kw_max=(
                self.effective_capabilities.grid_import_limit_kw
                if kind is ActionKind.GRID_CHARGE
                else self.effective_capabilities.grid_export_limit_kw
            ),
            expected_financial_value_pln=None,
            reason_codes=(
                ("pv_surplus_export_charge_ceiling",) if kind is ActionKind.PV_EXPORT else
                ("grid_charge_arbitrage",)
                if kind is ActionKind.GRID_CHARGE
                else ("battery_export_arbitrage",)
            ),
        )

    async def _restore_unowned_local(
        self, reason: str, lease_lost: asyncio.Event
    ) -> dict[str, object]:
        from .control_store import ensure_controller_state
        from .sigenergy_control import SigenergyController

        if not self.settings.battery_actuation_live or not self.settings.ha_token:
            return {"result": "local_restore_not_live", "verified": False}
        failure_reason = None
        physical: dict[str, object] = {"verified": False}
        try:
            async with HaClient(
                self.settings.ha_url,
                self.settings.ha_token,
                verify_ssl=self.settings.ha_verify_ssl,
            ) as ha:
                outcome = await SigenergyController(
                    ha, self.settings, capabilities=self.effective_capabilities,
                    on_event=lambda event: self._control_diagnostic(None, event),
                ).fallback(
                    reason, cancel_event=lease_lost
                )
            verified = bool(outcome.control.physical_verified)
            failure_reason = outcome.control.failure_reason
            physical = {
                "verified": verified,
                "entity_readback": outcome.control.entity_readback,
                "failure_reason": failure_reason,
                "verification": outcome.verification,
                "phase_timings_ms": outcome.phase_timings_ms,
                "latency_ms": outcome.control.latency_ms,
            }
        except Exception as exc:  # noqa: BLE001 - persist recovery rather than admitting work
            verified = False
            failure_reason = f"local_restore_exception:{type(exc).__name__}"
            physical["failure_reason"] = failure_reason
        with self.store.session() as session:
            record_outcome(
                session,
                None,
                phase="RESTORE",
                observed_state="LOCAL_MSC" if verified else "RECOVERY_REQUIRED",
                physical=physical,
                reason=reason,
                error_code=None if verified else "local_restore_unverified",
            )
            state = ensure_controller_state(session)
            state.state = "LOCAL_MSC" if verified else "RECOVERY_REQUIRED"
            state.last_fallback_at = utcnow()
            state.last_fallback_verified = verified
            state.lockout_reason = failure_reason
            state.updated_at = utcnow()
        if verified:
            await self._finish_battery_notification(utcnow(), reason)
        return {
            "result": "local" if verified else "recovery_required",
            "verified": verified,
            "reason": reason,
            "failure_reason": failure_reason,
        }

    async def fallback_battery(
        self, reason: str, *, command_id: str | None = None
    ) -> dict[str, object]:
        """Explicit OFF/local recovery. Never enters Remote EMS."""
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict"}
            stop, lost, task = lease
            try:
                with self.store.session() as session:
                    action = get_in_flight(session)
                if action is not None:
                    return await self._restore_action(
                        action.action_id, ActionStatus.ABORTED, reason, lost
                    )
                return await self._restore_unowned_local(reason, lost)
            finally:
                await self._stop_battery_lease_renewal(stop, task)

    def _start_battery_lease(self) -> tuple[asyncio.Event, asyncio.Event, asyncio.Task] | None:
        from .control_store import try_acquire_lease

        with self.store.session() as session:
            acquired = try_acquire_lease(
                session,
                owner_id=self.controller_owner_id,
                ttl_seconds=self.settings.battery_control_lease_ttl_seconds,
            )
        if not acquired:
            self._battery_lease_healthy = False
            return None
        self._battery_lease_healthy = True
        stop = asyncio.Event()
        lost = asyncio.Event()
        return stop, lost, asyncio.create_task(self._renew_battery_lease(stop, lost))

    async def _renew_battery_lease(self, stop: asyncio.Event, lost: asyncio.Event) -> None:
        from .control_store import renew_lease

        while not stop.is_set():
            try:
                await asyncio.wait_for(
                    stop.wait(),
                    timeout=self.settings.battery_control_lease_renew_interval_seconds,
                )
                return
            except TimeoutError:
                pass
            try:
                with self.store.session() as session:
                    renewed = renew_lease(
                        session,
                        owner_id=self.controller_owner_id,
                        ttl_seconds=self.settings.battery_control_lease_ttl_seconds,
                    )
            except Exception:  # noqa: BLE001 - lease uncertainty must stop actuation
                logger.exception("battery lease renewal failed")
                self._battery_lease_healthy = False
                lost.set()
                return
            if not renewed:
                self._battery_lease_healthy = False
                lost.set()
                return

    async def _stop_battery_lease_renewal(
        self, stop: asyncio.Event, task: asyncio.Task
    ) -> None:
        stop.set()
        try:
            await task
        except Exception:  # pragma: no cover - renewal handles and logs defensively
            logger.exception("battery lease renewal task failed")

    async def reconcile_battery_on_startup(self) -> dict[str, object]:
        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict"}
            stop, lost, task = lease
            try:
                with self.store.session() as session:
                    action = get_in_flight(session)
                if action is not None:
                    result = await self._restore_action(
                        action.action_id,
                        ActionStatus.ABORTED,
                        "startup_reconcile",
                        lost,
                    )
                else:
                    result = await self._restore_unowned_local("startup_reconcile", lost)
                if not lost.is_set():
                    self._last_battery_cycle_at = utcnow()
                return result
            finally:
                await self._stop_battery_lease_renewal(stop, task)

    async def shutdown_battery_control(self) -> dict[str, object]:
        from .control_store import release_lease

        async with self._battery_control_lock:
            lease = self._start_battery_lease()
            if lease is None:
                return {"result": "lease_conflict"}
            stop, lost, task = lease
            try:
                with self.store.session() as session:
                    action = get_in_flight(session)
                if action is None:
                    result = await self._restore_unowned_local("shutdown", lost)
                else:
                    result = await self._restore_action(
                        action.action_id, ActionStatus.ABORTED, "shutdown", lost
                    )
            finally:
                await self._stop_battery_lease_renewal(stop, task)
                with self.store.session() as session:
                    release_lease(session, owner_id=self.controller_owner_id)
            return result

    def active_action_status(self, now: dt.datetime | None = None) -> dict[str, object] | None:
        with self.store.session() as session:
            action = get_in_flight(session)
            if action is None:
                return None
            return {
                "action_id": action.action_id,
                "kind": action.kind,
                "status": action.status,
                "source_run_id": action.source_run_id,
                "interval_start": _aware(action.interval_start).isoformat(),
                "interval_end": _aware(action.interval_end).isoformat(),
                "requested_power_kw": action.requested_power_kw,
                "target_energy_kwh": action.target_energy_kwh,
                "delivered_energy_kwh": action.delivered_energy_kwh,
                "cutoff_soc_pct": action.cutoff_soc_pct,
                "failure_reason": action.failure_reason,
            }

    async def publish_battery_heartbeat(self) -> None:
        from .control_store import ensure_controller_state, lease_held_by

        now = utcnow()
        if (
            not self._battery_lease_healthy
            or self._last_battery_cycle_at is None
            or (now - self._last_battery_cycle_at).total_seconds()
            > self.settings.battery_control_heartbeat_expiry_seconds
        ):
            return
        with self.store.session() as session:
            state = ensure_controller_state(session)
            lease_held = lease_held_by(session, owner_id=self.controller_owner_id, now=now)
            if not lease_held:
                return
            action = get_in_flight(session)
            lockout_active = state.lockout_until is not None and _aware(state.lockout_until) > now
            lifecycle = action.status if action else "LOCKOUT" if lockout_active else "LOCAL_MSC"
            if state.state == "RECOVERY_REQUIRED" or lifecycle == "RECOVERY_REQUIRED":
                return
            state.last_heartbeat_at = now
            state.updated_at = now
            payload: dict[str, object] = {
                "ts": now.isoformat(),
                "state": lifecycle,
                "owner_id": self.controller_owner_id,
                "expires_at": (
                    now
                    + dt.timedelta(seconds=self.settings.battery_control_heartbeat_expiry_seconds)
                ).isoformat(),
            }
        if self._mqtt is not None:
            self._mqtt.publish_battery_heartbeat(payload)

    async def _watchdog_health(self, now: dt.datetime) -> WatchdogHealth:
        observed_at = utcnow()
        result = (False, "watchdog_health_unavailable")
        try:
            result = await self._read_watchdog_health(now)
            return result
        finally:
            self._watchdog_observation = (observed_at, result)

    async def _read_watchdog_health(self, now: dt.datetime) -> WatchdogHealth:
        started = time.monotonic()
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
        except Exception:
            return False, "watchdog_health_unavailable"
        return watchdog_health_from_ha(
            states.get(s.battery_control_watchdog_health_entity),
            states.get(s.battery_control_watchdog_ack_entity),
            now=now + dt.timedelta(seconds=time.monotonic() - started),
            timezone=s.tz,
            expiry_seconds=s.battery_control_heartbeat_expiry_seconds,
        )

    async def _evaluate_battery_authorization(
        self,
        intent: BatteryControlIntent,
        *,
        now: dt.datetime,
        interval_start: dt.datetime,
        plan_age: float,
        lease_held: bool,
        shadow: bool,
        source_run_id: str | None,
    ) -> tuple[SafetyReport, dict[str, object]]:
        from .control_store import expire_lockout_if_due, is_locked_out

        started = time.monotonic()
        watchdog_healthy, watchdog_reason = await self._watchdog_health(now)
        s = self.settings
        blockers: list[str] = list(self.capability_control_blockers)
        ev_states: dict[str, HaState | None] = {}
        if s.ev_control_enabled:
            if self._ev_control_lock.locked():
                blockers.append("ev_control_transaction_in_progress")
            else:
                # The last persisted EV sample may still say OFF after a verified ON.
                # HA supplies the relay edge and power source times in one read.
                try:
                    async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
                        ev_states = await ha.get_states([
                            s.ev_switch_entity, s.ev_power_entity, ENTITY_CONSUMED_POWER,
                            ENTITY_GRID_IMPORT_POWER, ENTITY_GRID_EXPORT_POWER,
                        ])
                except HaError:
                    blockers.append("ev_relay_state_unavailable")
                else:
                    blockers.extend(self._ev_entry_blockers(
                        ev_states, now + dt.timedelta(seconds=time.monotonic() - started)
                    ))
                if self._ev_control_lock.locked():
                    blockers.append("ev_control_transaction_in_progress")
        elapsed = time.monotonic() - started
        now += dt.timedelta(seconds=elapsed)
        plan_age += elapsed
        if intent.grid_charge:
            from .charge_strategy import charge_mode, charge_strategy_blocker

            if intent.charge_mode != charge_mode(s):
                blockers.append("charge_strategy_missing_or_changed")
            if s.battery_control_charge_strategy == "legacy_grid_first":
                strategy_reason = charge_strategy_blocker(
                    s, now, pv_kw=0.0, requested_kw=intent.requested_power_kw
                )
                if strategy_reason:
                    blockers.append(strategy_reason)
        if s.mode != "control":
            blockers.append("mode_not_control")
        if not s.battery_control_enabled:
            blockers.append("battery_control_disabled")
        if not lease_held:
            blockers.append("lease_not_held")
        with self.store.session() as session:
            expire_lockout_if_due(session, now=now)
            lockout_active = is_locked_out(session, now=now)
        if lockout_active:
            blockers.append("control_backoff_active")
        if plan_age > s.battery_control_max_plan_age_seconds:
            blockers.append("plan_stale")
        if now >= intent.expiry:
            blockers.append("action_expired")
        telemetry_stale, _ = self._telemetry_stale(now)
        if telemetry_stale:
            blockers.append("telemetry_stale")
        soc_pct, soc_age = self._latest_soc_with_age(now)
        if soc_pct is None:
            blockers.append("soc_unavailable")
        elif soc_age is None or soc_age > s.battery_control_max_soc_age_seconds:
            blockers.append("soc_stale")
        elif intent.grid_charge and soc_pct >= (
            intent.cutoff_soc_pct - s.battery_control_charge_cutoff_margin_pct
        ):
            blockers.append("charge_soc_cutoff")
        elif intent.export and soc_pct <= (
            intent.cutoff_soc_pct + s.battery_control_discharge_cutoff_margin_pct
        ):
            blockers.append("export_soc_cutoff")
        if ((intent.grid_charge or intent.export) and not telemetry_stale
                and "ev_start_waiting_for_site_measurement" not in blockers):
            with self.store.session() as session:
                telemetry = session.execute(
                    select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
                ).scalar_one_or_none()
            load_kw = telemetry.load_kw if telemetry else None
            if ev_states:
                load_kw = _float_state(ev_states.get(ENTITY_CONSUMED_POWER))
            if telemetry is None or any(
                value is None or not math.isfinite(value) or value < 0.0
                for value in (load_kw, telemetry.pv_kw)
            ):
                blockers.append("live_meter_effect_unavailable")
            else:
                assert load_kw is not None and telemetry.pv_kw is not None
                pv_kw = telemetry.pv_kw or 0.0
                minimum_effect = s.battery_control_min_actionable_meter_effect_kw
                capabilities = self.effective_capabilities
                if intent.export:
                    pv_contribution_kw = (
                        pv_kw if pv_kw > s.battery_control_export_pv_threshold_kw else 0.0
                    )
                    bounded_power_kw = export_command_limit_kw(
                        intent.requested_power_kw,
                        capabilities,
                        house_demand_kw=load_kw,
                        pv_power_kw=pv_contribution_kw,
                        eta_discharge=s.eta_discharge,
                        meter_limit_kw=intent.expected_grid_kw_max
                        if intent.expected_grid_kw_max is not None
                        else capabilities.grid_export_limit_kw,
                    )
                    expected_export_kw = (
                        bounded_power_kw * s.eta_discharge
                        + pv_contribution_kw
                        - load_kw
                    )
                    if expected_export_kw < minimum_effect:
                        blockers.append("live_export_below_actionable_meter_effect")
                    if bounded_power_kw < s.battery_control_min_command_kw:
                        blockers.append("live_export_headroom_exceeded")
                else:
                    bounded_power_kw = charge_command_limit_kw(
                        intent.requested_power_kw,
                        capabilities,
                        house_demand_kw=load_kw,
                        pv_power_kw=pv_kw,
                        eta_charge=s.eta_charge,
                    )
                    expected_import_kw = (
                        bounded_power_kw / s.eta_charge
                        + load_kw
                        - pv_kw
                    )
                    if expected_import_kw < minimum_effect:
                        blockers.append("live_grid_charge_below_actionable_meter_effect")
                    if bounded_power_kw < s.battery_control_min_command_kw:
                        blockers.append("live_grid_charge_headroom_exceeded")
        prices = self._future_prices(now)
        if not self._have_current_price(prices, now):
            blockers.append("current_price_unavailable")
        if intent.grid_charge and not s.battery_control_grid_charge_enabled:
            blockers.append("grid_charge_disabled")
        if (intent.export or intent.pv_export) and not s.battery_export_enabled:
            blockers.append("export_disabled")
        if not watchdog_healthy:
            blockers.append("watchdog_unhealthy")
        with self.store.session() as session:
            run = session.get(Run, source_run_id) if source_run_id else None
        if run is None or run.status != "ok":
            blockers.append("plan_not_ok")
        evidence: dict[str, object] = {
            "would_authorize": not blockers,
            "source_run_status": run.status if run else None,
            "watchdog_reason": watchdog_reason,
        }
        return (
            SafetyReport(
                status=Status.OK if not blockers else Status.BLOCKED,
                control_enabled=s.battery_actuation_live,
                control_authorized=not blockers,
                control_blockers=blockers,
            ),
            evidence,
        )


    def _ev_entry_blockers(
        self, states: dict[str, HaState | None], now: dt.datetime,
    ) -> list[str]:
        s = self.settings
        relay = states.get(s.ev_switch_entity)
        if not relay or relay.state not in {"on", "off"} or relay.last_changed is None:
            return ["ev_relay_state_unavailable"]
        edge = _aware(relay.last_changed)

        def reported_after_switch(entity: str, max_age: float) -> bool:
            state = states.get(entity)
            report = (state.last_reported or state.last_updated) if state else None
            return bool(report and edge < _aware(report) <= now
                        and (now - _aware(report)).total_seconds() <= max_age
                        and _float_state(state) is not None)

        blockers = []
        if not all(reported_after_switch(entity, s.battery_control_max_telemetry_age_seconds)
                   for entity in (ENTITY_CONSUMED_POWER, ENTITY_GRID_IMPORT_POWER,
                                  ENTITY_GRID_EXPORT_POWER)):
            blockers.append("ev_start_waiting_for_site_measurement")
        if relay.state == "on":
            ev = self._latest_ev_telemetry()
            if ev is None or ev.stale or (now - _aware(ev.ts)).total_seconds() > 120:
                blockers.append("active_ev_telemetry_stale")
            watts = _float_state(states.get(s.ev_power_entity))
            if (not reported_after_switch(s.ev_power_entity, 120)
                    or watts is None or watts < 0
                    or ((now - edge).total_seconds() < s.ev_power_start_grace_minutes * 60
                        and watts < 1000 * s.ev_min_charging_power_kw)):
                blockers.append("ev_start_waiting_for_measured_load")
        return blockers


def _aware(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _float_state(state) -> float | None:  # noqa: ANN001
    value = state.as_float() if state is not None else None
    return value if value is not None and math.isfinite(value) else None


def _state_age_seconds(  # noqa: ANN001
    state, now: dt.datetime, *, use_last_reported: bool = False
) -> float:
    timestamp = state.last_reported if use_last_reported else None
    timestamp = timestamp or state.last_updated
    return max(0.0, (now - _aware(timestamp)).total_seconds())
