"""Application service: orchestrates collection, optimisation and publishing.

Holds the long-lived dependencies (settings, store, MQTT publisher) and exposes the unit
jobs the scheduler calls. Optimiser runs and plan steps are bounded operational state;
physical telemetry, prices, settlements, and actions are permanent history.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import math
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select

from .battery_loop import BatteryMixin
from .capabilities import (
    CapabilityResolution,
    EffectiveCapabilities,
    EquipmentCapabilities,
    resolve_capabilities,
)
from .config import (
    SIGENERGY_MODE_STANDBY,
    Settings,
)
from .ev import (
    EV_FULL_TARGET_SOC_PCT,
    EvRequirements,
    apply_ev_shortfall_warning,
    build_ev_requirements,
    ev_commitment,
    ev_readiness_target_soc_pct,
)
from .ev_control import (
    EvControlDecision,
    apply_ev_relay_decision,
    decide_ev_control,
    ev_fault_status,
    ev_live_state,
    relay_failure_backoff_decision,
    state_bool,
)
from .explain import classify_next_action
from .ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_CONSUMED_POWER,
    ENTITY_GRID_EXPORT_POWER,
    ENTITY_GRID_IMPORT_POWER,
    ENTITY_PV_POWER,
    ENTITY_SOC,
    HaClient,
    _split_battery_power,
)
from .mode_optimiser import ModeOptimiseResult, ModeOptimiserParams, optimise_modes_bounded
from .mqtt_publish import MqttConfig, MqttPublisher
from .planning import (
    FORECAST_HISTORY_RETENTION_DAYS,
    PlanningMixin,
    has_complete_telemetry_coverage,
    hourly_from_map,
    regular_state_samples,
    soc_pct_or_reserve,
)
from .pstryk_client import PstrykClient
from .safety import SafetyInputs, Status, evaluate
from .sigen_adapter import SigenHaAdapter
from .store import (
    BatteryActionRow,
    CapabilitySnapshotRow,
    EvControlStatus,
    EvTelemetry,
    Forecast,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    SiteConfiguration,
    Store,
    Telemetry,
    utcnow,
)
from .watchdog import watchdog_health_from_ha as watchdog_health_from_ha

logger = logging.getLogger(__name__)
OPERATIONAL_HISTORY_DAYS = 30
PLANNING_INCOMPLETE_REASON = "planning attempt incomplete or interrupted"


def log_site_telemetry(*, stale: bool) -> None:
    """Keep healthy samples quiet while making stale telemetry operationally visible."""
    log = logger.warning if stale else logger.debug
    log("Collected telemetry (stale=%s)", stale)


def log_ev_telemetry(
    *,
    soc_pct: float | None,
    status: str | None,
    switch_on: bool | None,
    fault: bool,
    stale: bool,
) -> None:
    """Keep normal EV samples quiet while surfacing unsafe or incomplete inputs."""
    log = logger.warning if fault or stale else logger.debug
    log(
        "Collected EV telemetry (soc=%s, status=%s, switch=%s, fault=%s, stale=%s)",
        soc_pct,
        status,
        switch_on,
        fault,
        stale,
    )


def log_ev_control_decision(action: str, reason: str, *, changed: bool = False) -> None:
    """Log relay actions and changed no-op decisions; demote repeated no-ops."""
    log = logger.info if action != "none" or changed else logger.debug
    log("EV control action=%s reason=%s", action, reason)


class Service(BatteryMixin, PlanningMixin):
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self._mqtt: MqttPublisher | None = None
        self.ev_charge_to_100_active = False
        self.ev_grid_connection_status: str | None = None
        self.ev_grid_connection_sampled_at: dt.datetime | None = None
        self.controller_owner_id = str(uuid.uuid4())
        self._battery_control_lock = asyncio.Lock()
        self._planning_lock = asyncio.Lock()
        self._ev_control_lock = asyncio.Lock()
        self._planning_in_progress = False
        self._battery_lease_healthy = False
        self._last_battery_cycle_at: dt.datetime | None = None
        self._battery_economic_shortfall: tuple[str, dt.datetime, dt.datetime] | None = None
        self.discovered_capabilities: EquipmentCapabilities | None = None
        self.accepted_capabilities = self._load_accepted_capabilities()
        self.capability_discovery_error: str | None = None
        self._capability_discovery_at: dt.datetime | None = None
        self._last_capability_error: str | None = None
        self._last_capability_error_at: dt.datetime | None = None
        self.capability_drift = False
        self._capability_resolution = self._resolve_capabilities(self.accepted_capabilities)
        self._record_site_configuration()

    @property
    def effective_capabilities(self) -> EffectiveCapabilities:
        effective = self._capability_resolution.effective
        if effective is None:
            raise ValueError(
                "capabilities unresolved: " + ", ".join(self._capability_resolution.errors)
            )
        return effective

    @property
    def capability_control_blockers(self) -> list[str]:
        blockers = ["capability_drift"] if self.capability_drift else []
        if self._capability_resolution.effective is None:
            blockers.append("capability_unresolved")
        return blockers

    def _resolve_capabilities(
        self, equipment: EquipmentCapabilities | None
    ) -> CapabilityResolution:
        s = self.settings
        return resolve_capabilities(
            equipment,
            battery_capacity_kwh=s.battery_capacity_kwh,
            battery_max_charge_kw=s.battery_max_charge_kw,
            battery_max_discharge_kw=s.battery_max_discharge_kw,
            inverter_ac_limit_kw=s.inverter_limit_kw,
            site_import_limit_kw=s.site_import_limit_kw,
            site_export_limit_kw=s.site_export_limit_kw,
            export_operating_margin_pct=s.export_operating_margin_pct,
        )

    def _load_accepted_capabilities(self) -> EquipmentCapabilities | None:
        with self.store.session() as session:
            row = session.get(CapabilitySnapshotRow, "accepted")
        if row is None:
            return None
        try:
            return EquipmentCapabilities.from_dict(json.loads(row.snapshot_json))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            logger.exception("Stored capability snapshot is invalid; ignoring it")
            return None

    def _accept_capabilities(self, capabilities: EquipmentCapabilities) -> None:
        fingerprint = capabilities.fingerprint
        if fingerprint is None:
            raise ValueError("cannot accept invalid capability discovery")
        payload = json.dumps(capabilities.as_dict(), sort_keys=True, separators=(",", ":"))
        with self.store.session() as session:
            row = session.get(CapabilitySnapshotRow, "accepted")
            if row is None:
                session.add(
                    CapabilitySnapshotRow(
                        key="accepted", fingerprint=fingerprint, snapshot_json=payload
                    )
                )
            else:
                row.fingerprint = fingerprint
                row.snapshot_json = payload
                row.accepted_at = utcnow()
        self.accepted_capabilities = capabilities

    async def reconcile_capabilities(self) -> dict[str, object]:
        """Refresh read-only discovery while retaining cache/fallback on any sensor blip."""
        s = self.settings
        self.capability_discovery_error = None
        current: EquipmentCapabilities | None = None
        if s.ha_token:
            try:
                from .charge_strategy import charge_mode

                required_modes = frozenset(
                    {
                        SIGENERGY_MODE_STANDBY,
                        charge_mode(s),
                        s.battery_control_export_command_mode,
                        s.battery_control_export_pv_command_mode,
                    }
                )
                async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
                    current = await SigenHaAdapter(
                        ha,
                        mode_select_entity=s.battery_control_mode_select_entity,
                        required_modes=required_modes,
                        rated_capacity_entity=s.capability_rated_capacity_entity,
                        rated_charge_entity=s.capability_rated_charge_entity,
                        rated_discharge_entity=s.capability_rated_discharge_entity,
                    ).discover_capabilities()
            except Exception as exc:  # noqa: BLE001 - cache/fallback is the recovery path
                self.capability_discovery_error = f"{type(exc).__name__}: {exc}"
        else:
            self.capability_discovery_error = "ha_token_unset"

        self.discovered_capabilities = current
        if current is not None and current.valid:
            if self.accepted_capabilities is None:
                self._accept_capabilities(current)
            else:
                self.capability_drift = (
                    current.fingerprint != self.accepted_capabilities.fingerprint
                )
                if not self.capability_drift:
                    # Only valid matching evidence can clear drift, never an outage.
                    self._accept_capabilities(current)
        elif current is not None:
            self.capability_discovery_error = "; ".join(current.validation_errors)

        selected = self.accepted_capabilities
        self._capability_resolution = self._resolve_capabilities(selected)
        self._capability_discovery_at = utcnow()
        if self.capability_discovery_error:
            self._last_capability_error = self.capability_discovery_error
            self._last_capability_error_at = self._capability_discovery_at
        return self.capability_status()

    def capability_status(self) -> dict[str, object]:
        s = self.settings
        return {
            "state": (
                "drift"
                if self.capability_drift
                else "unresolved"
                if self._capability_resolution.effective is None
                else "cached"
                if self.capability_discovery_error and self.accepted_capabilities is not None
                else "fallback"
                if self.capability_discovery_error
                else "ok"
            ),
            "discovered": (
                self.discovered_capabilities.as_dict()
                if self.discovered_capabilities is not None
                else None
            ),
            "accepted": (
                self.accepted_capabilities.as_dict()
                if self.accepted_capabilities is not None
                else None
            ),
            "configured": {
                "battery_capacity_kwh": s.battery_capacity_kwh,
                "battery_max_charge_kw": s.battery_max_charge_kw,
                "battery_max_discharge_kw": s.battery_max_discharge_kw,
                "inverter_ac_limit_kw": s.inverter_limit_kw,
                "site_import_limit_kw": s.site_import_limit_kw,
                "site_export_limit_kw": s.site_export_limit_kw,
                "export_operating_margin_pct": s.export_operating_margin_pct,
            },
            "effective": (
                self._capability_resolution.effective.as_dict()
                if self._capability_resolution.effective is not None
                else None
            ),
            "errors": list(self._capability_resolution.errors),
            "discovery_error": self.capability_discovery_error,
            "discovery_observed_at": (
                self._capability_discovery_at.isoformat() if self._capability_discovery_at else None
            ),
            "last_discovery_error": self._last_capability_error,
            "last_discovery_error_at": (
                self._last_capability_error_at.isoformat()
                if self._last_capability_error_at else None
            ),
            "evidence_source": (
                "accepted_cache" if self.accepted_capabilities is not None
                and (self.discovered_capabilities is None or not self.discovered_capabilities.valid)
                else "discovery" if self.accepted_capabilities is not None
                else "configured_fallback"
            ),
            "drift": self.capability_drift,
            "control_blockers": self.capability_control_blockers,
        }

    def _record_site_configuration(self) -> None:
        """Record physical and economic assumptions only when they change."""
        s = self.settings
        values = {
            "battery_capacity_kwh": s.battery_capacity_kwh,
            "battery_max_charge_kw": s.battery_max_charge_kw,
            "battery_max_discharge_kw": s.battery_max_discharge_kw,
            "battery_hard_soc_min_pct": 0.0,
            "battery_soc_min_pct": s.battery_soc_min_pct,
            "battery_soc_max_pct": s.battery_soc_max_pct,
            "battery_round_trip_efficiency": s.battery_round_trip_efficiency,
            "site_import_limit_kw": s.site_import_limit_kw,
            "site_export_limit_kw": s.site_export_limit_kw,
            "export_operating_margin_pct": s.export_operating_margin_pct,
            "inverter_limit_kw": s.inverter_limit_kw,
            "degradation_cost_pln_per_kwh": s.degradation_cost_pln_per_kwh,
            "import_price_adjustment_pln_kwh": s.import_price_adjustment_pln_kwh,
            "ev_capacity_kwh": s.ev_capacity_kwh,
            "ev_charge_power_kw": s.ev_charge_power_kw,
            "ev_charge_efficiency": s.ev_charge_efficiency,
        }
        payload = json.dumps(values, sort_keys=True, separators=(",", ":"))
        config_hash = hashlib.sha256(payload.encode()).hexdigest()
        with self.store.session() as session:
            latest = session.execute(
                select(SiteConfiguration).order_by(SiteConfiguration.effective_at.desc()).limit(1)
            ).scalar_one_or_none()
            if latest is None or latest.config_hash != config_hash:
                session.add(SiteConfiguration(config_hash=config_hash, values_json=payload))

    # --- lifecycle ---------------------------------------------------------
    def start_mqtt(self) -> None:
        if self._mqtt is not None:
            return
        s = self.settings
        if not s.mqtt_enabled or not s.mqtt_host:
            logger.info("MQTT disabled or host unset; skipping MQTT startup")
            return
        cfg = MqttConfig(
            host=s.mqtt_host,
            port=s.mqtt_port,
            username=s.mqtt_username,
            password=s.mqtt_password,
            tls=s.mqtt_tls,
            discovery_prefix=s.mqtt_discovery_prefix,
            node_id=s.mqtt_node_id,
            client_id=s.mqtt_client_id,
        )
        try:
            pub = MqttPublisher(cfg)
            pub.connect()
            self._mqtt = pub
        except Exception as exc:
            logger.warning("MQTT startup failed: %s", exc)
            self._mqtt = None

    def stop_mqtt(self) -> None:
        if self._mqtt is not None:
            try:
                self._mqtt.disconnect()
            finally:
                self._mqtt = None

    # --- jobs --------------------------------------------------------------
    async def collect_telemetry(self) -> None:
        s = self.settings
        if not s.ha_token:
            logger.debug("No HA token configured; skipping telemetry collection")
            return
        async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
            snap = await ha.snapshot()
            if s.battery_control_backup_soc_entity:
                reserve_states = await ha.get_states([s.battery_control_backup_soc_entity])
                self._backup_reserve_state = reserve_states.get(s.battery_control_backup_soc_entity)
        with self.store.session() as session:
            session.merge(
                Telemetry(
                    ts=snap.ts,
                    soc_pct=snap.soc_pct,
                    batt_charge_kw=snap.batt_charge_kw,
                    batt_discharge_kw=snap.batt_discharge_kw,
                    pv_kw=snap.pv_kw,
                    load_kw=snap.load_kw,
                    grid_import_kw=snap.grid_import_kw,
                    grid_export_kw=snap.grid_export_kw,
                    ems_mode=snap.ems_mode,
                    stale=snap.stale,
                )
            )
        log_site_telemetry(stale=snap.stale)
        await self._watchdog_health(utcnow())
        if (
            self.capability_discovery_error and not snap.stale
            and 0 <= (utcnow() - _aware(snap.ts)).total_seconds()
            <= s.battery_control_max_telemetry_age_seconds
        ):
            await self.reconcile_capabilities()

    async def collect_ev_telemetry(self) -> None:
        """Collect EV SoC/plug state and charger relay protection telemetry."""
        s = self.settings
        if not s.ha_token:
            return
        entity_ids = [
            s.ev_soc_entity,
            s.ev_charging_status_entity,
            s.ev_charging_active_entity,
            s.ev_charge_to_100_entity,
            s.ev_switch_entity,
            s.ev_power_entity,
            s.ev_grid_connection_entity,
            *s.ev_fault_entities,
        ]
        async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
            states = await ha.get_states(entity_ids)
        soc = states.get(s.ev_soc_entity)
        status = states.get(s.ev_charging_status_entity)
        active = states.get(s.ev_charging_active_entity)
        charge_to_100 = states.get(s.ev_charge_to_100_entity)
        switch = states.get(s.ev_switch_entity)
        power = states.get(s.ev_power_entity)
        grid_connection = states.get(s.ev_grid_connection_entity)
        fault_states = [states.get(entity_id) for entity_id in s.ev_fault_entities]
        fault, fault_stale = ev_fault_status(fault_states)
        self.ev_charge_to_100_active = state_bool(charge_to_100) is True
        self.ev_grid_connection_status = (
            grid_connection.state
            if grid_connection
            and grid_connection.state not in {"unknown", "unavailable"}
            else None
        )
        self.ev_grid_connection_sampled_at = utcnow()
        switch_on = state_bool(switch)
        soc_pct = soc.as_float() if soc else None
        charging_status = (
            status.state if status and status.state not in {"unknown", "unavailable"} else None
        )
        power_w = power.as_float() if power else None
        row = EvTelemetry(
            ts=utcnow(),
            soc_pct=soc_pct,
            charging_status=charging_status,
            charging_active=state_bool(active),
            switch_on=switch_on,
            switch_changed=switch.last_changed if switch else None,
            power_kw=power_w / 1000.0 if power_w is not None else None,
            fault=fault,
            stale=fault_stale or soc_pct is None or charging_status is None or switch_on is None,
        )
        with self.store.session() as session:
            session.add(row)
        log_ev_telemetry(
            soc_pct=row.soc_pct,
            status=row.charging_status,
            switch_on=row.switch_on,
            fault=row.fault,
            stale=row.stale,
        )

    async def control_ev_charging(
        self, now: dt.datetime | None = None, *, force_off: bool = False
    ) -> None:
        async with self._ev_control_lock:
            await self._control_ev_charging(now, force_off=force_off)

    def ev_planning_signature(self) -> tuple[object, ...]:
        """Material changes only: avoids replanning for every watt or relay readback."""
        now = utcnow()
        ev = ev_live_state(self._latest_ev_telemetry(), now)
        if not self.settings.ev_control_enabled:
            return (
                "observed_load", ev.power_kw is not None and math.isfinite(ev.power_kw)
                and ev.power_kw >= self.settings.ev_min_charging_power_kw,
            )
        local = now.astimezone(ZoneInfo(self.settings.tz))
        available = ev.charging_status in (
            self.settings.ev_active_charging_statuses if ev.switch_on
            else self.settings.ev_start_charging_statuses
        ) and not ev.fault and ev.soc_pct is not None
        return (
            available, ev.fault, self.ev_charge_to_100_active,
            int(ev.soc_pct // 5) if ev.soc_pct is not None else None,
            ev.soc_pct is not None
            and ev.soc_pct >= ev_readiness_target_soc_pct(now, self.settings),
            local.date(),
            self.settings.ev_readiness_start_hour <= local.hour
            < self.settings.ev_readiness_end_hour,
        )

    async def _control_ev_charging(
        self, now: dt.datetime | None = None, *, force_off: bool = False
    ) -> None:
        """Apply the current EV plan, or force an OFF-only recovery decision."""
        s = self.settings
        if not s.ev_control_enabled:
            return
        now = now or utcnow()
        ev = self._latest_ev_telemetry()
        planned_on: bool | None = None
        previous_control: EvControlStatus | None = None
        with self.store.session() as session:
            previous_control = session.get(EvControlStatus, "current")
            run = session.execute(select(Run).order_by(Run.ts.desc()).limit(1)).scalar_one_or_none()
            if (
                self._planning_in_progress
                and run is not None
                and run.status == "blocked"
                and run.reason == PLANNING_INCOMPLETE_REASON
            ):
                # Keep the last EV instruction only while its replacement is actively
                # being computed. A completed or failed newer attempt remains authoritative.
                run = session.execute(
                    select(Run).order_by(Run.ts.desc()).offset(1).limit(1)
                ).scalar_one_or_none()
            if (
                run is not None
                and run.status in {"ok", "low_confidence"}
                and (now - _aware(run.ts)).total_seconds() <= 30 * 60
            ):
                step = session.execute(
                    select(PlanStep)
                    .where(PlanStep.run_id == run.run_id)
                    .where(PlanStep.interval_start <= now)
                    .order_by(PlanStep.interval_start.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if step is not None:
                    step_start = _aware(step.interval_start)
                    if now < step_start + dt.timedelta(hours=step.dt_hours):
                        planned_on = bool(step.ev_planned_on)

        if force_off:
            planned_on = None
        live = ev_live_state(ev, now)
        grid_connection_status = self.ev_grid_connection_status
        if (
            self.ev_grid_connection_sampled_at is None
            or (now - _aware(self.ev_grid_connection_sampled_at)).total_seconds()
            > s.ev_grid_connection_max_sample_age_seconds
        ):
            grid_connection_status = None
        decision = (
            EvControlDecision(False, "turn_off", "upstream pipeline failure; forcing OFF")
            if force_off
            else decide_ev_control(
                s,
                live,
                planned_on=planned_on,
                now=now,
                grid_connection_status=grid_connection_status,
                force_charge=self.ev_charge_to_100_active and planned_on is True,
            )
        )
        decision = relay_failure_backoff_decision(
            decision,
            previous_control,
            now,
            s.ev_relay_failure_backoff_minutes,
        )
        if decision.action == "turn_on" and s.battery_actuation_live:
            with self.store.session() as session:
                site = session.execute(
                    select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
                ).scalar_one_or_none()
                active_charge_kw = session.execute(
                    select(BatteryActionRow.requested_power_kw)
                    .where(BatteryActionRow.kind == "GRID_CHARGE")
                    .where(BatteryActionRow.status.in_([
                        "STARTING", "ACTIVE", "RESTORING_LOCAL", "RECOVERY_REQUIRED",
                    ]))
                    .order_by(BatteryActionRow.requested_power_kw.desc()).limit(1)
                ).scalar_one_or_none() or 0.0
            # OFF/recovery remains independent of battery monitoring. Both entry
            # paths defer while the other controller has an in-flight transaction.
            if self._battery_control_lock.locked():
                decision = EvControlDecision(
                    False, "none", "waiting for battery transaction before EV start"
                )
            elif (
                site is None or site.stale
                or site.grid_import_kw is None or site.grid_export_kw is None
                or site.load_kw is None or site.pv_kw is None
                or any(not math.isfinite(value) for value in (
                    site.grid_import_kw, site.grid_export_kw, site.load_kw, site.pv_kw,
                ))
                or (now - _aware(site.ts)).total_seconds()
                > s.battery_control_max_telemetry_age_seconds
            ):
                decision = EvControlDecision(
                    False, "none", "waiting for fresh site headroom before EV start"
                )
            elif (
                max(
                    site.grid_import_kw - site.grid_export_kw,
                    site.load_kw + active_charge_kw / s.eta_charge - site.pv_kw,
                ) + s.ev_charge_power_kw
                > self.effective_capabilities.site_import_limit_kw
            ):
                decision = EvControlDecision(
                    False, "none", "EV start deferred: site import headroom exhausted"
                )
        if decision.action != "none":
            if not s.ha_token:
                decision = EvControlDecision(
                    False,
                    "turn_off",
                    "CRITICAL: Home Assistant credential unavailable; OFF could not be attempted",
                )
                logger.error("EV charger actuation alarm: %s", decision.reason)
            else:
                try:
                    async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
                        decision = await apply_ev_relay_decision(
                            ha,
                            s.ev_switch_entity,
                            decision,
                            settle_seconds=s.ev_relay_settle_seconds,
                            verify_interval_seconds=s.ev_relay_verify_interval_seconds,
                            verify_timeout_seconds=s.ev_relay_verify_timeout_seconds,
                        )
                except Exception as exc:
                    logger.exception("EV Home Assistant control channel unavailable")
                    decision = EvControlDecision(
                        False,
                        "turn_off",
                        "CRITICAL: Home Assistant control channel unavailable "
                        f"({type(exc).__name__}); OFF could not be confirmed",
                    )
        decision_changed = previous_control is None or (
            previous_control.desired_on != decision.desired_on
            or previous_control.planned_on != planned_on
            or previous_control.action != decision.action
            or previous_control.reason != decision.reason
        )
        with self.store.session() as session:
            status_ts = (
                previous_control.ts
                if previous_control is not None
                and decision.action == "none"
                and "relay retry backoff" in decision.reason
                else now
            )
            session.merge(
                EvControlStatus(
                    key="current",
                    ts=status_ts,
                    desired_on=decision.desired_on,
                    planned_on=planned_on,
                    action=decision.action,
                    reason=decision.reason,
                )
            )
        log_ev_control_decision(
            decision.action,
            decision.reason,
            changed=decision_changed,
        )

    async def refresh_prices(self, days_ahead: int = 2, history_days: int | None = None) -> int:
        from .diagnostics import error_code, provider_result

        try:
            return await self._refresh_prices(days_ahead, history_days)
        except Exception as exc:
            provider_result(self.store, "pstryk_prices", error=error_code(exc))
            raise

    async def _refresh_prices(self, days_ahead: int = 2, history_days: int | None = None) -> int:
        s = self.settings
        if not s.pstryk_api_key:
            logger.debug("No Pstryk key configured; skipping price refresh")
            return 0
        now = utcnow()
        start = now.replace(minute=0, second=0, microsecond=0)
        if history_days is not None:
            start = start - dt.timedelta(days=history_days)
        end = now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(days=days_ahead)
        async with PstrykClient(s.pstryk_api_key, s.pstryk_base_url) as client:
            frames = await client.fetch_pricing(start, end)
        count = 0
        with self.store.session() as session:
            for fr in frames:
                session.merge(
                    Price(
                        interval_start=fr.interval_start,
                        tge=fr.tge,
                        service=fr.service,
                        distribution=fr.distribution,
                        excise=fr.excise,
                        vat=fr.vat,
                        base=fr.base,
                        buy_gross=fr.buy_gross,
                        full_price=fr.full_price,
                        sell_gross=fr.sell_gross,
                        is_cheap=fr.is_cheap,
                        is_expensive=fr.is_expensive,
                        source="api",
                        fetched_at=now,
                    )
                )
                count += 1
        logger.info("Refreshed %d price frames", count)
        from .diagnostics import provider_result

        provider_result(self.store, "pstryk_prices", error=None if frames else "empty_response",
                        coverage=[fr.interval_start.isoformat() for fr in frames
                                  if fr.buy_gross is not None and fr.sell_gross is not None])
        return count

    async def refresh_meter_values(self, days_back: int = 7) -> int:
        from .diagnostics import error_code, provider_result

        try:
            return await self._refresh_meter_values(days_back)
        except Exception as exc:
            provider_result(self.store, "pstryk_meter", error=error_code(exc))
            raise

    async def _refresh_meter_values(self, days_back: int = 7) -> int:
        """Reconcile complete Pstryk billing intervals in the refreshed window."""
        s = self.settings
        if not s.pstryk_api_key:
            logger.debug("No Pstryk key configured; skipping meter refresh")
            return 0
        now = utcnow()
        end = now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
        start = end - dt.timedelta(days=max(1, days_back))
        async with PstrykClient(s.pstryk_api_key, s.pstryk_base_url) as client:
            frames = await client.fetch_meter_values(start, end, resolution="hour")
        fetched_at = utcnow()
        with self.store.session() as session:
            for frame in frames:
                session.merge(
                    PstrykMeterInterval(
                        interval_start=frame.interval_start,
                        interval_end=frame.interval_end,
                        import_kwh=frame.import_kwh,
                        export_kwh=frame.export_kwh,
                        balance_kwh=frame.balance_kwh,
                        resolution="hour",
                        source="pstryk",
                        fetched_at=fetched_at,
                    )
                )
        logger.info("Refreshed %d authoritative Pstryk meter intervals", len(frames))
        from .diagnostics import provider_result

        provider_result(self.store, "pstryk_meter", error=None if frames else "empty_response",
                        coverage=[fr.interval_start.isoformat() for fr in frames])
        return len(frames)

    async def bootstrap(self) -> None:
        """One-shot startup backfill so load calibration and the price chart have history
        immediately instead of only after hours/days of live collection."""
        price_days = self.settings.pstryk_history_bootstrap_days
        if price_days > 0:
            try:
                await self.refresh_prices(history_days=price_days)
            except Exception:  # pragma: no cover - network dependent
                logger.exception("price history bootstrap failed")
        meter_days = self.settings.pstryk_meter_history_bootstrap_days
        if meter_days > 0:
            try:
                await self.refresh_meter_values(days_back=meter_days)
            except Exception:  # pragma: no cover - network dependent
                logger.exception("Pstryk meter history bootstrap failed")
        try:
            await self.bootstrap_telemetry_history(self.settings.telemetry_history_bootstrap_days)
        except Exception:  # pragma: no cover - network dependent
            logger.exception("telemetry history bootstrap failed")

    async def bootstrap_telemetry_history(self, days: int) -> int:
        """Backfill physical history from Home Assistant for calibration and replay.

        Idempotent: skipped when telemetry already reaches back far enough.
        """
        s = self.settings
        if not s.ha_token or days <= 0:
            return 0
        now = utcnow()
        start = (now - dt.timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
        completed_end = now.replace(minute=0, second=0, microsecond=0)
        with self.store.session() as session:
            coverage_complete = has_complete_telemetry_coverage(session, start, completed_end)
        if coverage_complete:
            logger.info("Complete telemetry history already present; skipping bootstrap")
            return 0
        entities = {
            "soc_pct": ENTITY_SOC,
            "pv_kw": ENTITY_PV_POWER,
            "load_kw": ENTITY_CONSUMED_POWER,
            "grid_import_kw": ENTITY_GRID_IMPORT_POWER,
            "grid_export_kw": ENTITY_GRID_EXPORT_POWER,
            "batt_power_kw": ENTITY_BATTERY_POWER,
        }
        histories: dict[str, dict[dt.datetime, float]] = {}
        async with HaClient(s.ha_url, s.ha_token, verify_ssl=s.ha_verify_ssl) as ha:
            for field, eid in entities.items():
                try:
                    states = await ha.get_history(eid, start, completed_end)
                except Exception:  # pragma: no cover - network dependent
                    logger.warning("history fetch failed for %s", eid, exc_info=True)
                    states = []
                histories[field] = regular_state_samples(states, start, completed_end)

        ticks = sorted({tick for samples in histories.values() for tick in samples})
        count = 0
        with self.store.session() as session:
            for tick in ticks:
                charge_kw, discharge_kw = _split_battery_power(histories["batt_power_kw"].get(tick))
                row = session.get(Telemetry, tick)
                if row is None:
                    row = Telemetry(
                        ts=tick,
                        soc_pct=None,
                        pv_kw=None,
                        load_kw=None,
                        grid_import_kw=None,
                        grid_export_kw=None,
                        batt_charge_kw=None,
                        batt_discharge_kw=None,
                        stale=True,
                    )
                    session.add(row)
                for field in (
                    "soc_pct",
                    "pv_kw",
                    "load_kw",
                    "grid_import_kw",
                    "grid_export_kw",
                ):
                    value = histories[field].get(tick)
                    if value is not None:
                        setattr(row, field, value)
                if charge_kw is not None and discharge_kw is not None:
                    row.batt_charge_kw = charge_kw
                    row.batt_discharge_kw = discharge_kw
                row.stale = any(
                    getattr(row, field) is None
                    for field in (
                        "soc_pct",
                        "pv_kw",
                        "load_kw",
                        "grid_import_kw",
                        "grid_export_kw",
                        "batt_charge_kw",
                        "batt_discharge_kw",
                    )
                )
                count += 1
        logger.info("Bootstrapped %d five-minute telemetry samples", count)
        return count

    async def run_optimise(
        self, *, prepare: Callable[[], Awaitable[None]] | None = None
    ) -> str:
        """Serialize attempts and retain failure evidence even before inputs exist."""
        async with self._planning_lock:
            now = utcnow()
            run_id = uuid.uuid4().hex
            self._planning_in_progress = True
            try:
                # A process exit leaves a non-actionable interrupted attempt, not an old plan.
                with self.store.session() as session:
                    session.add(Run(
                        run_id=run_id, ts=now, mode=self.settings.mode,
                        horizon_hours=0, known_price_hours=0, status="blocked",
                        reason=PLANNING_INCOMPLETE_REASON,
                        safety=json.dumps({"planning_outcome": "incomplete"}),
                    ))
                if prepare is not None:
                    await prepare()
                return await self._run_optimise(run_id, now)
            except (Exception, asyncio.CancelledError) as exc:
                reason = f"planning failed: {type(exc).__name__}: {exc}"
                with self.store.session() as session:
                    session.merge(Run(
                        run_id=run_id, ts=now, mode=self.settings.mode,
                        horizon_hours=0, known_price_hours=0, status="blocked",
                        reason=reason,
                        safety=json.dumps({
                            "planning_outcome": "failed", "blockers": [reason],
                            "control_authorized": False,
                        }),
                    ))
                raise
            finally:
                self._planning_in_progress = False

    async def _run_optimise(self, run_id: str, now: dt.datetime) -> str:
        s = self.settings
        attempt_started_at = now
        now = utcnow()
        with self.store.session() as session:
            plant_source_at = session.scalar(
                select(Telemetry.ts).order_by(Telemetry.ts.desc()).limit(1)
            )

        soc_start_pct = self._latest_soc_pct()
        telemetry_stale, stale_reasons = self._telemetry_stale(now)
        prices = self._future_prices(now)
        have_current_price = self._have_current_price(prices, now)
        known_hours = self._known_price_hours(prices, now)

        (
            pv_map,
            load_map,
            pv_conf,
            load_conf,
            pv_correction,
            load_point_confidence,
            load_diagnostics,
        ) = await self._forecast_maps_live(now, prices)
        capabilities = self.effective_capabilities
        ev_live = self._latest_ev_telemetry()
        ev_row_fresh = bool(
            ev_live is not None and 0 <= (now - _aware(ev_live.ts)).total_seconds() <= 10 * 60
        )
        ev_soc_trustworthy = bool(
            ev_row_fresh and ev_live is not None
            and not ev_live.stale and ev_live.soc_pct is not None
        )
        ev_available = bool(
            s.ev_control_enabled
            and ev_row_fresh
            and ev_live is not None
            and not ev_live.stale
            and not ev_live.fault
            and ev_live.soc_pct is not None
            and ev_live.soc_pct < EV_FULL_TARGET_SOC_PCT
            and ev_live.charging_status
            in (
                s.ev_active_charging_statuses if ev_live.switch_on else s.ev_start_charging_statuses
            )
        )
        expected_connection_at = None
        expected_return_expired = False
        if (
            ev_soc_trustworthy and ev_live is not None and not ev_live.fault
            and ev_live.soc_pct is not None
            and ev_live.soc_pct < EV_FULL_TARGET_SOC_PCT
            and ev_live.charging_status == s.ev_unplugged_status
        ):
            expected_connection_at = self._ev_unplugged_since(ev_live) + dt.timedelta(
                minutes=s.ev_expected_absence_minutes
            )
            if expected_connection_at <= now:
                expected_return_expired = True
                expected_connection_at = None
        candidate_intervals = self._build_intervals(
            prices,
            pv_map,
            load_map,
            now=now,
            ev_available=ev_available,
        )
        interval_starts = [
            dt.datetime.fromisoformat(i.interval_start)
            for i in candidate_intervals if i.ev_available
        ]
        ev_requirements = (
            build_ev_requirements(
                ev_live.soc_pct,
                now,
                interval_starts,
                s,
                interval_hours=[i.dt_hours for i in candidate_intervals if i.ev_available],
            )
            if ev_soc_trustworthy and ev_live is not None and ev_live.soc_pct is not None
            else EvRequirements(now, 0, 0)
        )
        intervals = self._build_intervals(
            prices,
            pv_map,
            load_map,
            now=now,
            ev_available=ev_available,
            ev_departure_at=ev_requirements.departure_at,
        )
        # An unmanaged charger is observed load, not a flexible relay schedule.
        # Carry measured power only through the current remaining slot; later
        # slots wait for new observations rather than assuming a future session.
        observed_ev_kwh = 0.0
        if (
            not s.ev_control_enabled and intervals and ev_row_fresh
            and ev_live is not None and not ev_live.stale
            and ev_live.power_kw is not None and math.isfinite(ev_live.power_kw)
            and ev_live.power_kw >= s.ev_min_charging_power_kw
        ):
            observed_ev_kwh = ev_live.power_kw * intervals[0].dt_hours
            if ev_soc_trustworthy and ev_live.soc_pct is not None:
                observed_ev_kwh = min(observed_ev_kwh, ev_requirements.target_ac_kwh)
            first = intervals[0]
            intervals[0] = replace(
                first, load_energy_kwh=first.load_energy_kwh + observed_ev_kwh,
            )
            load_map = {
                **load_map,
                dt.datetime.fromisoformat(first.interval_start): intervals[0].load_energy_kwh,
            }
        if ev_available and ev_live is not None and ev_live.switch_changed is not None:
            dwell_end = _aware(ev_live.switch_changed) + dt.timedelta(
                minutes=s.ev_min_on_minutes if ev_live.switch_on else s.ev_min_off_minutes
            )
            intervals = [
                replace(slot, ev_available=False)
                if (
                    not ev_live.switch_on
                    and dt.datetime.fromisoformat(slot.interval_start) < dwell_end
                )
                else replace(slot, ev_must_charge=True)
                if ev_live.switch_on and dt.datetime.fromisoformat(slot.interval_start) < dwell_end
                else slot
                for slot in intervals
            ]
        have_pv = bool(pv_map) and pv_conf in {"ok", "cached"}
        have_load = bool(load_map) and load_conf == "ok"
        # Intervals exist only where Pstryk has published, so this is the horizon the
        # solver actually saw — not the configured fetch bound.
        effective_horizon_hours = sum(i.dt_hours for i in intervals)

        safety = evaluate(
            SafetyInputs(
                telemetry_stale=telemetry_stale,
                telemetry_stale_reasons=stale_reasons,
                have_current_price=have_current_price,
                have_pv_forecast=have_pv,
                have_load_forecast=have_load,
                known_price_hours=known_hours,
                horizon_hours=effective_horizon_hours,
                min_price_hours=s.optimise_min_price_hours,
                mode_is_control=s.mode == "control",
                battery_control_enabled=s.battery_control_enabled,
                max_plan_age_seconds=s.battery_control_max_plan_age_seconds,
                max_telemetry_age_seconds=s.battery_control_max_telemetry_age_seconds,
                economic_action=False,  # planning path; live control authorization is separate
            )
        )

        if pv_conf == "cached":
            # Bounded old forecast is an economic-quality warning, not a live-data waiver.
            safety.warnings.append(
                "PV forecast uses 1–6h old cache; economic confidence reduced"
            )
        params = self.optimiser_params(ev_requirements if ev_available else None)
        soc_start_kwh = (
            soc_pct_or_reserve(soc_start_pct, s.battery_soc_min_pct)
            / 100.0
            * capabilities.battery_capacity_kwh
        )

        objective = None
        solve_ms = 0.0
        steps = []
        solver_provenance: dict[str, str | float | None] = {
            "solver_name": None,
            "termination_status": None,
            "solution_status": None,
            "solver_version": None,
            "configured_time_limit_seconds": None,
            "incumbent_objective_pln": None,
            "best_bound_pln": None,
            "gap": None,
        }
        status = safety.status
        ev_schedule_fixed_after_timeout = False
        solver_diagnostics: dict[str, object] = {}
        result: ModeOptimiseResult | None = None
        if intervals and safety.status != Status.BLOCKED:
            result = await optimise_modes_bounded(intervals, soc_start_kwh, params)
            ev_schedule_fixed_after_timeout = result.ev_schedule_fixed_after_timeout
            solver_diagnostics = result.diagnostics
            if ev_schedule_fixed_after_timeout:
                safety.warnings.append(
                    "EV schedule fixed after joint-search timeout; battery/grid plan re-solved "
                    "within that schedule and the readiness commitment. Only an optimal "
                    "final solve is actionable"
                )
            objective = result.objective_pln
            solve_ms = result.solve_ms
            steps = result.steps
            solver_provenance = {
                key: result.solver if key == "solver_name" else getattr(result, key)
                for key in solver_provenance
            }
            if result.status != "optimal":
                status = Status.BLOCKED
                safety.blockers.append(f"solver status: {result.status}")

        commitment = ev_commitment(ev_requirements, steps, s, now, available=ev_available)
        commitment["expected_connection_at"] = (
            expected_connection_at.isoformat() if expected_connection_at else None
        )
        commitment["expected_return_expired"] = expected_return_expired
        commitment["control_enabled"] = s.ev_control_enabled
        commitment["observed_current_slot_ac_kwh"] = observed_ev_kwh
        if not s.ev_control_enabled:
            commitment["availability_assumption"] = (
                "automatic EV control disabled; only measured charging in the current slot "
                "is included as fixed load; no scheduled EV delivery assumed"
            )
        elif expected_connection_at is not None:
            commitment["availability_assumption"] = (
                "expected return after observed unplugging is informational only; "
                "charging excluded until connection is observed"
            )
        elif expected_return_expired:
            commitment["availability_assumption"] = (
                "expected return missed; charging excluded until connection is observed"
            )
        elif not ev_available:
            commitment["availability_assumption"] = "unavailable; no expected return assumed"
        commitment["schedule_fixed_after_timeout"] = ev_schedule_fixed_after_timeout
        shortfall_reason = "availability and physical limits apply"
        overnight = solver_diagnostics.get("overnight_ev")
        if isinstance(overnight, dict):
            commitment["optimization_scope"] = (
                "overnight charging reserved by published buy tariff before battery planning"
            )
            if status != Status.BLOCKED:
                excluded = overnight["excluded_slots"]
                shortfall_reason = "not enough eligible time before the morning deadline"
                if excluded:
                    shortfall_reason += "; excluded slots: " + ", ".join(
                        f"{count} {reason}" for reason, count in excluded.items()
                    )
        elif not ev_available:
            shortfall_reason = str(commitment["availability_assumption"])
        if commitment["shortfall_ac_kwh"]:
            shortfall_slots = math.ceil(
                float(commitment["shortfall_ac_kwh"]) / (s.ev_charge_power_kw * s.step_hours)
            )
            apply_ev_shortfall_warning(
                safety, replace(ev_requirements, minimum_shortfall_slots=shortfall_slots),
                s.step_minutes, reason=shortfall_reason,
            )
        decision = classify_next_action(
            steps,
            buy_price=intervals[0].buy_price if intervals else None,
            sell_price=intervals[0].sell_price if intervals else None,
            future_max_buy=max((i.buy_price for i in intervals), default=None),
            future_max_sell=max((i.sell_price for i in intervals), default=None),
        )

        published_at = utcnow()
        if status != Status.BLOCKED and not any(
            _aware(dt.datetime.fromisoformat(step.interval_start)) <= published_at
            < _aware(dt.datetime.fromisoformat(step.interval_start))
            + dt.timedelta(hours=step.dt_hours) for step in steps
        ):
            status = Status.BLOCKED
            safety.blockers.append("replacement plan has no publication-time coverage")
        if (published_at - attempt_started_at).total_seconds() > (
            s.battery_control_max_plan_age_seconds
        ):
            status = Status.BLOCKED
            safety.blockers.append("replacement plan expired before publication")
        publication_stale, publication_reasons = self._telemetry_stale(published_at)
        if status != Status.BLOCKED and publication_stale:
            status = Status.BLOCKED
            safety.blockers.extend(publication_reasons)
        forecast_durations = dict(self._interval_grid(prices, now))

        with self.store.session() as session:
            retention_start = now - dt.timedelta(days=FORECAST_HISTORY_RETENTION_DAYS)
            session.execute(delete(Forecast).where(Forecast.interval_start < retention_start))
            for hour, energy in hourly_from_map(pv_map, forecast_durations).items():
                session.add(
                    Forecast(
                        run_id=run_id,
                        interval_start=hour,
                        kind="pv",
                        value=energy,
                        confidence=pv_conf or "low_confidence",
                    )
                )
                session.add(
                    Forecast(
                        run_id=run_id,
                        interval_start=hour,
                        kind="pv_raw",
                        value=energy / pv_correction,
                        confidence=pv_conf or "low_confidence",
                    )
                )
            for hour, energy in hourly_from_map(load_map, forecast_durations).items():
                point_confidences = [
                    confidence
                    for start, confidence in load_point_confidence.items()
                    if start.replace(minute=0, second=0, microsecond=0) == hour
                ]
                session.add(
                    Forecast(
                        run_id=run_id,
                        interval_start=hour,
                        kind="load",
                        value=energy,
                        confidence=(
                            "ok"
                            if point_confidences
                            and all(confidence == "ok" for confidence in point_confidences)
                            else "low_confidence"
                        ),
                    )
                )
            session.merge(
                Run(
                    run_id=run_id,
                    ts=attempt_started_at,
                    mode=s.mode,
                    horizon_hours=effective_horizon_hours,
                    known_price_hours=known_hours,
                    objective_pln=objective,
                    status=status.value,
                    reason=("; ".join(safety.blockers) if status == Status.BLOCKED
                            and safety.blockers else decision.reason),
                    safety=json.dumps(
                        {
                            **safety.as_dict(),
                            "status": status.value,
                            "plan_timing": {
                                "model_start_at": now.isoformat(),
                                "published_at": published_at.isoformat(),
                                "model_to_publication_seconds": (
                                    published_at - now
                                ).total_seconds(),
                                "ev_source_at": _aware(ev_live.ts).isoformat() if ev_live else None,
                                "plant_source_at": _aware(plant_source_at).isoformat()
                                if plant_source_at else None,
                            },
                            "planning_outcome": "completed",
                            "forecast_diagnostics": {
                                "pv": {"confidence": pv_conf}, "load": load_diagnostics,
                            },
                            "solver_diagnostics": solver_diagnostics,
                            "capabilities": self.capability_status(),
                            "ev_commitment": commitment,
                        }
                    ),
                    solve_ms=solve_ms,
                    **solver_provenance,
                )
            )
            for step in steps:
                step_start = (
                    dt.datetime.fromisoformat(step.interval_start)
                    if _is_iso(step.interval_start)
                    else now
                )
                session.add(
                    PlanStep(
                        run_id=run_id,
                        interval_start=step_start,
                        dt_hours=step.dt_hours,
                        planner_mode=step.mode.value,
                        commanded_battery_kwh=step.commanded_battery_kwh,
                        battery_charge_kwh=step.battery_charge_kwh,
                        battery_discharge_kwh=step.battery_discharge_kwh,
                        grid_import_kwh=step.grid_import_kwh,
                        grid_export_kwh=step.grid_export_kwh,
                        soc_kwh_end=step.soc_kwh_end,
                        soc_pct_end=step.soc_pct_end,
                        expected_cost_pln=step.expected_cost_pln,
                        reason_codes=json.dumps(step.reason_codes),
                        ev_charge_kwh=step.ev_charge_kwh,
                        ev_planned_on=step.ev_charge_kwh > 1e-6,
                    )
                )

        if result is not None:
            from .diagnostics import solver_result

            solver_result(
                self.store, run_id, status=result.status, actionable=status == Status.OK,
                diagnostics=solver_diagnostics,
                replay={"intervals": [asdict(i) for i in intervals], "params": asdict(params),
                        "soc_start_kwh": soc_start_kwh},
            )
        logger.info("Optimise run %s status=%s objective=%s", run_id, status.value, objective)
        return run_id

    def cleanup_operational_history(self, now: dt.datetime | None = None) -> dict[str, int]:
        """Bound planner artifacts while retaining actual history indefinitely."""
        now = now or utcnow()
        forecast_cutoff = now - dt.timedelta(days=FORECAST_HISTORY_RETENTION_DAYS)
        run_cutoff = now - dt.timedelta(days=OPERATIONAL_HISTORY_DAYS)
        with self.store.session() as session:
            forecast_result = session.execute(
                delete(Forecast).where(Forecast.interval_start < forecast_cutoff)
            )
            old_run_ids = select(Run.run_id).where(Run.ts < run_cutoff)
            session.execute(delete(PlanStep).where(PlanStep.run_id.in_(old_run_ids)))
            session.execute(delete(Forecast).where(Forecast.run_id.in_(old_run_ids)))
            run_result = session.execute(delete(Run).where(Run.ts < run_cutoff))
        return {
            "forecasts": int(getattr(forecast_result, "rowcount", 0) or 0),
            "runs": int(getattr(run_result, "rowcount", 0) or 0),
        }

    def optimiser_params(self, ev: EvRequirements | None = None) -> ModeOptimiserParams:
        s = self.settings
        capabilities = self.effective_capabilities
        return ModeOptimiserParams(
            charge_strategy=s.battery_control_charge_strategy,
            pv_first_verified=s.battery_control_pv_first_verified,
            pv_first_night_verified=s.battery_control_pv_first_night_verified,
            pv_lat=s.pv_lat,
            pv_lon=s.pv_lon,
            battery_capacity_kwh=capabilities.battery_capacity_kwh,
            soc_min_kwh=capabilities.battery_capacity_kwh * s.battery_soc_min_pct / 100.0,
            battery_hard_min_kwh=0.0,
            soc_max_kwh=capabilities.battery_capacity_kwh * s.battery_soc_max_pct / 100.0,
            max_charge_kw=capabilities.battery_max_charge_kw,
            max_discharge_kw=capabilities.battery_max_discharge_kw,
            eta_charge=s.eta_charge,
            eta_discharge=s.eta_discharge,
            site_import_limit_kw=capabilities.site_import_limit_kw,
            site_export_limit_kw=capabilities.export_operating_limit_kw,
            inverter_limit_kw=capabilities.inverter_ac_limit_kw,
            degradation_cost_pln_per_kwh=s.degradation_cost_pln_per_kwh,
            import_price_adjustment_pln_kwh=s.import_price_adjustment_pln_kwh,
            export_enabled=s.battery_export_enabled,
            grid_charge_enabled=s.battery_control_grid_charge_enabled,
            activation_margin_pln_kwh=s.battery_control_activation_margin_pln_kwh,
            fixed_activation_cost_pln=s.battery_control_fixed_activation_cost_pln,
            grid_charge_margin_pln_kwh=s.grid_charge_margin_pln_kwh,
            minimum_export_spread_pln_kwh=s.minimum_export_spread_pln_kwh,
            minimum_action_power_kw=s.battery_control_min_command_kw,
            minimum_meter_effect_power_kw=(
                s.battery_control_min_actionable_meter_effect_kw
            ),
            terminal_soc_salvage_pln_kwh=s.terminal_soc_salvage_pln_kwh,
            terminal_soc_salvage_auto=s.terminal_soc_salvage_auto,
            ev_charge_power_kw=s.ev_charge_power_kw if ev else 0.0,
            ev_target_slots=ev.target_slots if ev else 0,
            ev_minimum_slots=ev.minimum_slots if ev else 0,
            ev_joint=ev is not None,
            ev_minimum_ac_kwh=ev.minimum_ac_kwh if ev else 0.0,
            ev_target_ac_kwh=ev.target_ac_kwh if ev else 0.0,
            ev_optional_value_pln_kwh=s.ev_optional_value_pln_kwh,
            ev_cheap_price_pln_kwh=s.ev_cheap_price_pln_kwh,
            ev_force_charge=self.ev_charge_to_100_active if ev else False,
        )

    # --- helpers -----------------------------------------------------------
    def _latest_soc_pct(self) -> float | None:
        soc, _age = self._latest_soc_with_age(utcnow())
        return soc

    def _latest_soc_with_age(self, now: dt.datetime) -> tuple[float | None, float | None]:
        with self.store.session() as session:
            row = session.execute(
                select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
            ).scalar_one_or_none()
        if row is None:
            return None, None
        return row.soc_pct, max(0.0, (now - _aware(row.ts)).total_seconds())

    def _ev_unplugged_since(self, current: EvTelemetry) -> dt.datetime:
        """First observed unplugged sample since the last known connection.

        Unknown status samples do not prove a reconnection. Without a retained
        connected sample, use the earliest retained unplugged observation.
        Relay switch_changed is deliberately unrelated to this episode clock.
        """
        connected = set(self.settings.ev_start_charging_statuses) | set(
            self.settings.ev_active_charging_statuses
        )
        connected.discard(self.settings.ev_unplugged_status)
        with self.store.session() as session:
            last_connected = session.scalar(
                select(EvTelemetry.ts).where(
                    EvTelemetry.ts <= current.ts,
                    EvTelemetry.charging_status.in_(connected),
                ).order_by(EvTelemetry.ts.desc()).limit(1)
            )
            first_unplugged = select(EvTelemetry.ts).where(
                EvTelemetry.ts <= current.ts,
                EvTelemetry.charging_status == self.settings.ev_unplugged_status,
            )
            if last_connected is not None:
                first_unplugged = first_unplugged.where(EvTelemetry.ts > last_connected)
            observed = session.scalar(first_unplugged.order_by(EvTelemetry.ts).limit(1))
        return _aware(observed if observed is not None else current.ts)

    def _latest_ev_telemetry(self) -> EvTelemetry | None:
        with self.store.session() as session:
            return session.execute(
                select(EvTelemetry).order_by(EvTelemetry.ts.desc()).limit(1)
            ).scalar_one_or_none()

    def _telemetry_stale(self, now: dt.datetime) -> tuple[bool, list[str]]:
        with self.store.session() as session:
            row = session.execute(
                select(Telemetry).order_by(Telemetry.ts.desc()).limit(1)
            ).scalar_one_or_none()
        if row is None:
            return True, ["no telemetry collected yet"]
        age = (now - _aware(row.ts)).total_seconds()
        if age > self.settings.battery_control_max_telemetry_age_seconds:
            return True, [f"latest telemetry is {age / 60:.0f} min old"]
        return bool(row.stale), (["telemetry flagged stale"] if row.stale else [])

    def _future_prices(self, now: dt.datetime) -> list[Price]:
        floor = now.replace(minute=0, second=0, microsecond=0)
        horizon_end = floor + dt.timedelta(hours=self.settings.optimise_horizon_hours)
        with self.store.session() as session:
            rows = (
                session.execute(
                    select(Price)
                    .where(Price.interval_start >= floor)
                    .where(Price.interval_start < horizon_end)
                    .order_by(Price.interval_start)
                )
                .scalars()
                .all()
            )
        return list(rows)

    def _have_current_price(self, prices: list[Price], now: dt.datetime) -> bool:
        floor = now.replace(minute=0, second=0, microsecond=0)
        return any(_aware(p.interval_start) == floor and p.buy_gross is not None for p in prices)

    def _known_price_hours(self, prices: list[Price], now: dt.datetime) -> float:
        floor = now.replace(minute=0, second=0, microsecond=0)
        hours = 0.0
        expected = floor
        for p in sorted(prices, key=lambda x: x.interval_start):
            if _aware(p.interval_start) == expected and p.buy_gross is not None:
                hours += 1.0
                expected = expected + dt.timedelta(hours=1)
        return hours

def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def _is_iso(value: str) -> bool:
    try:
        dt.datetime.fromisoformat(value)
        return True
    except (ValueError, TypeError):
        return False
