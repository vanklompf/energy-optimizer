"""Forecast and interval construction used by the optimiser job."""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .forecast.load import LoadForecaster, LoadSample
from .forecast.pv import CORRECTION_MAX, CORRECTION_MIN, PvForecaster
from .ha_client import HaState
from .mode_optimiser import ModeIntervalInput
from .store import (
    BatteryActionRow,
    BatteryCommandEvent,
    EvTelemetry,
    Forecast,
    Price,
    PstrykMeterInterval,
    Run,
    Store,
    Telemetry,
)
from .telemetry_energy import complete_ev_hourly_energy, complete_hourly_energy

LOAD_LOOKBACK_DAYS = 28
FORECAST_HISTORY_RETENTION_DAYS = 14
PV_CALIBRATION_LOOKBACK_DAYS = 7
PV_CALIBRATION_MAX_HOURS = 12
PV_CALIBRATION_MIN_HOURS = 3
PV_CALIBRATION_MIN_HOURLY_KWH = 0.05
PV_CALIBRATION_MIN_TOTAL_KWH = 1.0
logger = logging.getLogger(__name__)


class PlanningMixin:
    """Interval grid and forecasts for Service."""

    settings: Settings
    store: Store

    def _interval_grid(
        self, prices: list[Price], now: dt.datetime | None = None
    ) -> list[tuple[dt.datetime, float]]:
        """Expand hourly prices, keeping only the remainder of the current slot."""
        step_h = self.settings.step_hours
        substeps = max(1, int(round(1.0 / step_h)))
        grid: list[tuple[dt.datetime, float]] = []
        for p in sorted(prices, key=lambda x: x.interval_start):
            if p.buy_gross is None:
                continue
            hour_start = _aware(p.interval_start)
            for k in range(substeps):
                start = hour_start + dt.timedelta(hours=step_h * k)
                end = start + dt.timedelta(hours=step_h)
                if now is not None and end <= _aware(now):
                    continue
                actual_start = max(start, _aware(now)) if now is not None else start
                grid.append((actual_start, (end - actual_start).total_seconds() / 3600))
        return grid

    def _build_intervals(
        self,
        prices: list[Price],
        pv_map: dict[dt.datetime, float],
        load_map: dict[dt.datetime, float],
        *,
        now: dt.datetime | None = None,
        ev_available: bool = False,
        ev_departure_at: dt.datetime | None = None,
    ) -> list[ModeIntervalInput]:
        """Expand prices and attach forecasts plus EV availability/deadline flags."""
        intervals: list[ModeIntervalInput] = []
        hourly_prices = {_aware(p.interval_start): p for p in prices}
        zone = ZoneInfo(self.settings.tz)
        window_start = self.settings.ev_readiness_start_hour
        window_end = self.settings.ev_readiness_end_hour
        for start, duration in self._interval_grid(prices, now):
            p = hourly_prices[start.replace(minute=0, second=0, microsecond=0)]
            assert p.buy_gross is not None  # The shared grid excludes missing prices.
            aligned = start.replace(
                minute=start.minute // self.settings.step_minutes * self.settings.step_minutes,
                second=0, microsecond=0,
            )
            ratio = duration / self.settings.step_hours
            pv_energy = pv_map[start] if start in pv_map else pv_map.get(aligned, 0.0) * ratio
            load_energy = (
                load_map[start] if start in load_map else load_map.get(aligned, 0.0) * ratio
            )

            local = start.astimezone(zone)
            local_hour = local.hour + (local.minute + local.second / 60) / 60
            in_window = window_start <= local_hour < window_end
            intervals.append(ModeIntervalInput(
                interval_start=start.isoformat(),
                dt_hours=duration,
                pv_energy_kwh=pv_energy,
                load_energy_kwh=load_energy,
                buy_price=float(p.buy_gross),
                sell_price=float(p.sell_gross or 0.0),
                price_is_real=(p.source == "api"),
                ev_available=ev_available,
                ev_required_soon=bool(
                    ev_available and ev_departure_at and start < ev_departure_at
                ),
                ev_readiness_active=in_window,
                ev_top_up_progress=(local_hour - window_start) / (window_end - window_start)
                if in_window else 0.0,
                ev_opportunistic_allowed=True,
            ))
        return intervals

    async def _forecast_maps_live(
        self, now: dt.datetime, prices: list[Price]
    ) -> tuple[
        dict[dt.datetime, float],
        dict[dt.datetime, float],
        str | None,
        str | None,
        float,
        dict[dt.datetime, str],
        dict[str, Any],
    ]:
        """Compute PV and load forecasts on the optimiser's interval grid (in-memory).

        PV comes from the configured provider (Forecast.Solar); load from the rolling
        hour-of-day/weekday median of stored telemetry. Both return empty when their
        inputs are unavailable or sparse so safety can flag the run low-confidence.
        """
        grid = self._interval_grid(prices, now)
        pv_map, pv_conf, pv_correction = await self._pv_forecast_map(now, grid)
        load_map, load_conf, load_point_confidence, load_diagnostics = self._load_forecast_map(
            now, grid
        )
        return (
            pv_map,
            load_map,
            pv_conf,
            load_conf,
            pv_correction,
            load_point_confidence,
            load_diagnostics,
        )

    async def _pv_forecast_map(
        self, now: dt.datetime, grid: list[tuple[dt.datetime, float]]
    ) -> tuple[dict[dt.datetime, float], str | None, float]:
        s = self.settings
        if s.pv_forecast_provider == "none" or not s.pv_planes or not grid:
            return {}, None, 1.0
        correction_ratio = self._pv_correction_ratio(now)
        try:
            async with PvForecaster(
                s.pv_lat,
                s.pv_lon,
                s.pv_planes,
                provider=s.pv_forecast_provider,
                timezone=str(s.tz), store=self.store,
            ) as pvf:
                points = await pvf.forecast(correction_ratio=correction_ratio)
        except Exception:  # pragma: no cover - network dependent
            logger.warning("PV forecast failed", exc_info=True)
            return {}, None, correction_ratio
        if not points:
            return {}, None, correction_ratio
        hourly = {_aware(p.interval_start): p for p in points}
        confidence: set[str] = set()
        # Distribute each hour's energy across its sub-hour steps proportionally to dt.
        out: dict[dt.datetime, float] = {}
        for start, dt_hours in grid:
            hour = start.replace(minute=0, second=0, microsecond=0)
            point = hourly.get(hour)
            if point is not None:
                out[start] = point.energy_kwh * dt_hours
                confidence.add(point.confidence)
        # Judge only required intervals, but never relax a missing hour into zero PV.
        conf = ("low_confidence" if len(out) != len(grid) or confidence - {"ok", "cached"}
                else "cached" if "cached" in confidence else "ok")
        return out, conf, correction_ratio

    def _pv_correction_ratio(self, now: dt.datetime) -> float:
        """Compare measured PV with the latest forecast made before each completed hour."""
        end = _aware(now).astimezone(dt.UTC).replace(minute=0, second=0, microsecond=0)
        start = end - dt.timedelta(days=PV_CALIBRATION_LOOKBACK_DAYS)
        with self.store.session() as session:
            forecasts = (
                session.execute(
                    select(Forecast)
                    .join(Run, Run.run_id == Forecast.run_id)
                    .where(Forecast.kind == "pv_raw")
                    .where(Forecast.confidence == "ok")
                    .where(Forecast.interval_start >= start)
                    .where(Forecast.interval_start < end)
                    .where(Run.ts < Forecast.interval_start)
                    .order_by(Forecast.interval_start, Run.ts.desc())
                )
                .scalars()
                .all()
            )
            telemetry = (
                session.execute(
                    select(Telemetry)
                    .where(Telemetry.ts >= start)
                    .where(Telemetry.ts < end)
                    .order_by(Telemetry.ts)
                )
                .scalars()
                .all()
            )

            actions = session.scalars(
                select(BatteryActionRow).where(BatteryActionRow.interval_start < end)
            ).all()
            events = session.scalars(
                select(BatteryCommandEvent).where(BatteryCommandEvent.created_at < end)
            ).all()

        # The planned interval end is not proof that Remote EMS was restored.
        # Include entry and restoration, even if either overlaps only part of an hour.
        terminal_states = {"COMPLETED", "CANCELLED", "FAILED", "ABORTED"}
        verified_restores = [
            _aware(row.terminal_at)
            for row in actions
            if row.terminal_at and row.observed_state == "LOCAL_MSC"
            and row.status in terminal_states
        ]
        for event in events:
            if event.phase != "RESTORE" or event.observed_state != "LOCAL_MSC":
                continue
            try:
                physical = json.loads(event.physical_json or "null")
            except (ValueError, TypeError):
                continue
            if isinstance(physical, dict) and physical.get("verified") is True:
                verified_restores.append(_aware(event.created_at))
        control_windows = []
        for row in actions:
            if not (
                row.started_at or row.active_at or row.restore_started_at or row.attempt_count
                or row.status in {"STARTING", "ACTIVE", "RESTORING_LOCAL", "RECOVERY_REQUIRED"}
            ):
                continue  # Queued/blocked/skipped plans did not command the plant.
            entered = _aware(row.started_at or row.interval_start)
            restored = min((ts for ts in verified_restores if ts > entered), default=end)
            if (
                row.terminal_at
                and row.observed_state == "LOCAL_MSC"
                and row.status in terminal_states
                and _aware(row.terminal_at) > entered
            ):
                restored = _aware(row.terminal_at)
            control_windows.append((entered, restored))
        action_ids = {row.action_id for row in actions}
        for event in events:
            if event.phase != "ENTRY" or event.action_id in action_ids:
                continue
            entered = _aware(event.created_at) - dt.timedelta(
                milliseconds=max(0.0, event.latency_ms or 0.0)
            )
            restored = min((ts for ts in verified_restores if ts > entered), default=end)
            control_windows.append((entered, restored))
        latest_by_hour: dict[dt.datetime, float] = {}
        for forecast_row in forecasts:
            hour = _aware(forecast_row.interval_start).replace(minute=0, second=0, microsecond=0)
            latest_by_hour.setdefault(hour, forecast_row.value)

        telemetry_exclusions: set[dt.datetime] = set()
        for telemetry_row in telemetry:
            mode = (telemetry_row.ems_mode or "").casefold()
            # Mode-limited operation is not a weather observation. A nearly full
            # battery also makes unobserved local clipping plausible; omit rather
            # than invent the generation which would have been available.
            if mode.startswith("command ") or mode == "standby" or (
                telemetry_row.soc_pct is not None and telemetry_row.soc_pct >= 98.0
            ):
                telemetry_exclusions.add(
                    _aware(telemetry_row.ts).replace(minute=0, second=0, microsecond=0)
                )
        actual_by_hour = complete_hourly_energy(telemetry)
        candidates = {
            hour: forecast for hour, forecast in latest_by_hour.items()
            if forecast >= PV_CALIBRATION_MIN_HOURLY_KWH
        }
        excluded = {"incomplete_telemetry": 0, "control_overlap": 0, "telemetry_constraint": 0}
        clean = []
        for hour, forecast in sorted(candidates.items()):
            if hour not in actual_by_hour:
                excluded["incomplete_telemetry"] += 1
            elif any(
                entered < hour + dt.timedelta(hours=1) and restored > hour
                for entered, restored in control_windows
            ):
                excluded["control_overlap"] += 1
            elif hour in telemetry_exclusions:
                excluded["telemetry_constraint"] += 1
            else:
                clean.append((hour, forecast, actual_by_hour[hour]["pv"]))
        samples = clean[-PV_CALIBRATION_MAX_HOURS:]
        forecast_total = sum(forecast for _, forecast, _ in samples)
        sufficient = (
            len(samples) >= PV_CALIBRATION_MIN_HOURS
            and forecast_total >= PV_CALIBRATION_MIN_TOTAL_KWH
        )
        self.pv_calibration_diagnostics = {
            "status": "ok" if sufficient else "insufficient_clean_evidence",
            "daylight_forecast_hours": len(candidates),
            "clean_hours": len(clean),
            "selected_hours": len(samples),
            "excluded_hours": excluded,
            "clean_coverage_ratio": len(clean) / len(candidates) if candidates else 0.0,
        }
        logger.info("PV calibration coverage: %s", self.pv_calibration_diagnostics)
        if not sufficient:
            return 1.0

        actual_total = sum(actual for _, _, actual in samples)
        ratio = max(CORRECTION_MIN, min(CORRECTION_MAX, actual_total / forecast_total))
        logger.info(
            "PV calibration ratio %.3f from %d completed daylight hours (actual=%.3f kWh, "
            "raw forecast=%.3f kWh)",
            ratio,
            len(samples),
            actual_total,
            forecast_total,
        )
        return ratio

    def _load_forecast_map(
        self, now: dt.datetime, grid: list[tuple[dt.datetime, float]]
    ) -> tuple[
        dict[dt.datetime, float],
        str | None,
        dict[dt.datetime, str],
        dict[str, Any],
    ]:
        samples, coverage = self._load_history(now)
        if not grid:
            return {}, None, {}, {**coverage, "status": "missing_grid", "deficient_buckets": []}
        points = LoadForecaster(tz=self.settings.tz, lookback_days=LOAD_LOOKBACK_DAYS).forecast(
            samples, grid
        )
        # Preserve the existing missing-history behavior: diagnostics still describe every
        # affected interval, but the optimiser receives no fabricated load forecast.
        out = {_aware(p.interval_start): p.load_kwh for p in points} if samples else {}
        point_confidence = {_aware(p.interval_start): p.confidence for p in points}
        conf = "ok" if all(p.confidence == "ok" for p in points) else "low_confidence"
        zone = ZoneInfo(self.settings.tz)
        deficient: dict[tuple[int, bool], dict[str, Any]] = {}
        for point in points:
            if point.confidence == "ok":
                continue
            local = _aware(point.interval_start).astimezone(zone)
            key = (local.hour, local.weekday() >= 5)
            bucket = deficient.setdefault(
                key,
                {
                    "local_hour": local.hour,
                    "weekend": local.weekday() >= 5,
                    "distinct_dates": point.sample_count,
                    "required_distinct_dates": point.required_sample_count,
                    "affected_intervals": [],
                },
            )
            bucket["affected_intervals"].append(_aware(point.interval_start).isoformat())
        diagnostics: dict[str, Any] = {
            **coverage,
            "status": conf,
            "forecast_points": len(points),
            "low_confidence_points": sum(p.confidence != "ok" for p in points),
            "deficient_buckets": sorted(
                deficient.values(), key=lambda item: (item["weekend"], item["local_hour"])
            ),
        }
        return out, conf, point_confidence, diagnostics

    def _load_samples(self, now: dt.datetime) -> list[LoadSample]:
        """Hourly load history, reconciled to Pstryk's settlement boundary when available."""
        samples, _ = self._load_history(now)
        return samples

    def _load_history(self, now: dt.datetime) -> tuple[list[LoadSample], dict[str, Any]]:
        """Return reconciled samples plus coverage and rejection diagnostics."""
        completed_end = _aware(now).replace(minute=0, second=0, microsecond=0)
        lookback = completed_end - dt.timedelta(days=LOAD_LOOKBACK_DAYS)
        with self.store.session() as session:
            rows = (
                session.execute(
                    select(Telemetry)
                    .where(Telemetry.ts >= lookback)
                    .where(Telemetry.ts < completed_end)
                    .order_by(Telemetry.ts)
                )
                .scalars()
                .all()
            )
            ev_rows = session.execute(
                select(EvTelemetry)
                .where(EvTelemetry.ts >= lookback)
                .where(EvTelemetry.ts < completed_end)
                .order_by(EvTelemetry.ts)
            ).scalars().all()
            meter_rows = (
                session.execute(
                    select(PstrykMeterInterval)
                    .where(PstrykMeterInterval.interval_start >= lookback)
                    .where(PstrykMeterInterval.interval_start < completed_end)
                )
                .scalars()
                .all()
            )
        meter_by_hour = {
            _aware(row.interval_start).replace(minute=0, second=0, microsecond=0): row
            for row in meter_rows
        }
        energy_by_hour = complete_hourly_energy(rows)
        ev_by_hour = complete_ev_hourly_energy(ev_rows)
        missing_ev_hours = 0

        samples: list[LoadSample] = []
        for hour, energy in sorted(energy_by_hour.items()):
            meter = meter_by_hour.get(hour)
            if meter is None:
                continue
            # Both controlled and manual charging are modeled separately from
            # household demand. Missing EV history cannot establish a zero load.
            if hour not in ev_by_hour:
                missing_ev_hours += 1
                continue

            # Settlement-boundary balance. Pstryk import/export replace Sigen's grid
            # channels; Sigen remains the source for covered PV and battery energy.
            corrected_load = max(
                0.0,
                energy["pv"]
                + meter.import_kwh
                + energy["discharge"]
                - meter.export_kwh
                - energy["charge"],
            )
            if hour in ev_by_hour:
                corrected_load = max(0.0, corrected_load - ev_by_hour[hour])
            samples.append(LoadSample(ts=hour, load_kw=corrected_load))
        complete_hours = set(energy_by_hour)
        meter_hours = set(meter_by_hour)
        expected_hours = int((completed_end - lookback).total_seconds() // 3600)
        diagnostics: dict[str, Any] = {
            "lookback_days": LOAD_LOOKBACK_DAYS,
            "expected_completed_hours": expected_hours,
            "complete_telemetry_hours": len(complete_hours),
            "settled_meter_hours": len(meter_hours),
            "matched_hours": len(samples),
            "rejected_hours": {
                "incomplete_telemetry": max(0, expected_hours - len(complete_hours)),
                "missing_settlement": len(complete_hours - meter_hours),
                "settlement_without_complete_telemetry": len(meter_hours - complete_hours),
                "missing_ev_coverage": missing_ev_hours,
            },
        }
        return samples, diagnostics

def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def hourly_from_map(
    values: dict[dt.datetime, float],
    durations: dict[dt.datetime, float] | None = None,
) -> dict[dt.datetime, float]:
    """Aggregate energy, normalizing covered partial hours to full-hour forecasts."""
    out: dict[dt.datetime, float] = {}
    covered: dict[dt.datetime, float] = {}
    for ts, value in values.items():
        hour = _aware(ts).replace(minute=0, second=0, microsecond=0)
        out[hour] = out.get(hour, 0.0) + value
        if durations is not None:
            covered[hour] = covered.get(hour, 0.0) + durations.get(ts, 0.0)
    if durations is not None:
        return {hour: energy / covered[hour] for hour, energy in out.items()
                if covered.get(hour, 0.0) > 0}
    return out


def soc_pct_or_reserve(soc_pct: float | None, reserve_pct: float) -> float:
    return reserve_pct if soc_pct is None else soc_pct


def has_complete_telemetry_coverage(
    session: Session, start: dt.datetime, end: dt.datetime
) -> bool:
    """Whether every completed UTC hour has integrable PV/battery telemetry.

    A few samples at the beginning of a window do not establish a safe financial
    reconciliation history: one later recorder gap invalidates that hour. Keep the
    bootstrap read-only but fill any incomplete window on the next restart.
    """
    start = _aware(start).replace(minute=0, second=0, microsecond=0)
    end = _aware(end).replace(minute=0, second=0, microsecond=0)
    if end <= start:
        return True
    rows = session.execute(
        select(Telemetry).where(Telemetry.ts >= start).where(Telemetry.ts < end)
    ).scalars().all()
    covered = complete_hourly_energy(rows)
    hour = start
    while hour < end:
        if hour not in covered:
            return False
        hour += dt.timedelta(hours=1)
    return True


def regular_state_samples(
    states: list[HaState], start: dt.datetime, end: dt.datetime
) -> dict[dt.datetime, float]:
    """Resample recorder states every five minutes using time-correct hold semantics."""
    points = sorted(
        (
            (_aware(timestamp), state.as_float())
            for state in states
            if (timestamp := state.last_updated) is not None
        ),
        key=lambda item: item[0],
    )
    if not points:
        return {}

    samples: dict[dt.datetime, float] = {}
    tick = _aware(start)
    end = _aware(end)
    index = 0
    current: float | None = None
    while tick < end:
        while index < len(points) and points[index][0] <= tick:
            current = points[index][1]
            index += 1
        if current is not None:
            samples[tick] = current
        tick += dt.timedelta(minutes=5)
    return samples
