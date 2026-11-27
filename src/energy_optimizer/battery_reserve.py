"""Grid-connected Backup SoC is distinct from the native/off-grid cutoff."""
from __future__ import annotations

import datetime as dt
import math

from .config import Settings
from .ha_client import HaState

_FUTURE_REPORT_TOLERANCE_SECONDS = 0.05


def reserve_observation(
    state: HaState | None, settings: Settings, now: dt.datetime,
) -> dict[str, object]:
    value = state.as_float() if state else None
    source = (state.last_reported or state.last_updated) if state else None
    age = (now - source).total_seconds() if source else None
    reason = (
        "backup_reserve_missing_or_invalid"
        if value is None or not math.isfinite(value) or not 0 <= value <= 100 else
        "backup_reserve_stale"
        if age is None or not (
            -_FUTURE_REPORT_TOLERANCE_SECONDS <= age
            <= settings.battery_control_max_telemetry_age_seconds
        ) else
        "backup_reserve_mismatch"
        if abs(value - settings.battery_soc_min_pct) > 0.05 else None
    )
    return {
        "expected_pct": settings.battery_soc_min_pct,
        "observed_pct": value if value is not None and math.isfinite(value) else None,
        "source_at": source.isoformat() if source else None,
        "read_at": now.isoformat(), "verified": reason is None, "reason": reason,
    }
