"""PV production forecast (Forecast.Solar) with recent-error correction.

Requires configured PV plane geometry (lat/lon + one or more planes). A weather entity is
never treated as a PV forecast. The raw provider forecast is scaled by a capped
actual/forecast ratio over the trailing few hours to correct systematic bias.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import math
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx

from ..config import PvPlane
from ..diagnostics import provider_result, read_state, write_state
from ..store import Store, utcnow

logger = logging.getLogger(__name__)

FORECAST_SOLAR_BASE = "https://api.forecast.solar"
FRESH_CACHE_SECONDS = 3600
MAX_CACHE_SECONDS = 6 * 3600

# The correction ratio is clamped to avoid a single bad hour swinging the whole forecast.
CORRECTION_MIN = 0.5
CORRECTION_MAX = 1.5


@dataclass(slots=True)
class PvForecastPoint:
    interval_start: dt.datetime  # UTC
    energy_kwh: float
    confidence: str = "ok"


class PvForecaster:
    def __init__(
        self,
        lat: float,
        lon: float,
        planes: list[PvPlane],
        *,
        provider: str = "forecast_solar",
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
        timezone: str = "UTC",
        store: Store | None = None,
    ) -> None:
        self._lat = lat
        self._lon = lon
        self._planes = planes
        self._provider = provider
        self._timeout = timeout
        self._client = client
        self._owns_client = client is None
        self._timezone = timezone
        self._store = store
        self._complete = True
        self._cache_confidence = "ok"

    async def __aenter__(self) -> PvForecaster:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def forecast(self, correction_ratio: float | None = None) -> list[PvForecastPoint]:
        """Return hourly PV energy (kWh) forecast, corrected and confidence-tagged."""
        if self._provider == "none" or not self._planes:
            return []
        if self._provider != "forecast_solar":
            logger.warning("PV provider %s not implemented yet; returning empty", self._provider)
            return []

        client = self._client
        if client is None:
            raise RuntimeError("PvForecaster used outside of an async context manager")

        ratio = (
            _clamp(correction_ratio, CORRECTION_MIN, CORRECTION_MAX) if correction_ratio else 1.0
        )
        # Sum watt-hours across planes at each timestamp.
        totals: dict[dt.datetime, float] = {}
        coverage: dict[dt.datetime, int] = {}
        self._complete = True
        self._cache_confidence = "ok"
        for plane in self._planes:
            data = await self._fetch_forecast_solar(client, plane)
            if not data:
                self._complete = False
            for ts, wh in data.items():
                totals[ts] = totals.get(ts, 0.0) + wh
                coverage[ts] = coverage.get(ts, 0) + 1

        return [
            PvForecastPoint(
                interval_start=ts, energy_kwh=(wh / 1000.0) * ratio,
                confidence=(self._cache_confidence
                            if self._complete and coverage[ts] == len(self._planes)
                            else "low_confidence"),
            )
            for ts, wh in sorted(totals.items())
        ]

    async def _fetch_forecast_solar(
        self, client: httpx.AsyncClient, plane: PvPlane
    ) -> dict[dt.datetime, float]:
        # Forecast.Solar: /estimate/watthours/period/{lat}/{lon}/{dec}/{az}/{kwp}
        url = (
            f"{FORECAST_SOLAR_BASE}/estimate/watthours/period/"
            f"{self._lat}/{self._lon}/{plane.tilt}/{plane.azimuth}/{plane.peak_kwp}"
        )
        key = "pv_cache:" + hashlib.sha256((url + self._timezone).encode()).hexdigest()[:24]
        provider = "forecast_solar:" + key.split(":")[1]
        now = utcnow()
        cache = read_state(self._store, key) if self._store else {}

        def retained() -> dict[dt.datetime, float]:
            fetched = cache.get("fetched_at")
            age = (now - dt.datetime.fromisoformat(fetched)).total_seconds() if fetched else None
            if age is None or not 0 <= age <= MAX_CACHE_SECONDS:
                return {}
            if age > FRESH_CACHE_SECONDS:
                self._cache_confidence = "cached"
            return {dt.datetime.fromisoformat(ts): value
                    for ts, value in cache.get("points", {}).items()}

        if cache.get("next_fetch") and now < dt.datetime.fromisoformat(cache["next_fetch"]):
            return retained()
        # Anchor deadlines to the planning grid, not fractional request-start jitter.
        boundary = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
        next_fetch = boundary + dt.timedelta(minutes=30)
        retry_at = boundary + dt.timedelta(minutes=15)
        retry_reason = "transient_failure"
        try:
            # Provider-supplied night zeros make coverage explicit; UTC avoids DST ambiguity.
            # Keep the geometry cache key stable so existing 429 backoff survives upgrades.
            resp = await client.get(url, params={"full": 1, "time": "utc"})
            if resp.status_code == 429:
                retry_reason = "rate_limit"
                retry_after = resp.headers.get("Retry-After", "1800")
                try:
                    seconds = float(retry_after)
                    if not math.isfinite(seconds):
                        raise ValueError("invalid retry delay")
                    retry_at = utcnow() + dt.timedelta(seconds=max(1, seconds))
                except (ValueError, OverflowError):
                    try:
                        retry_at = parsedate_to_datetime(retry_after).astimezone(dt.UTC)
                    except (ValueError, TypeError):
                        retry_at = next_fetch
                retry_at = max(next_fetch, retry_at)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
                raise ValueError("invalid forecast response")
            message = payload.get("message") or {}
            if not isinstance(message, dict) or not isinstance(message.get("info", {}), dict):
                raise ValueError("invalid forecast metadata")
            timezone = message.get("info", {}).get("timezone", self._timezone)
            result: dict[dt.datetime, float] = {}
            for ts_str, wh in (payload.get("result") or {}).items():
                ts = _parse_local_naive_to_utc(ts_str, timezone)
                value = float(wh)
                if ts is None or not math.isfinite(value) or value < 0:
                    raise ValueError("invalid forecast point")
                result[ts] = value
            if not result:
                raise ValueError("empty forecast")
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            error = (f"http_{exc.response.status_code}"
                     if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__)
            logger.warning("Forecast.Solar fetch failed: plane_id=%s error=%s", provider, error)
            if self._store:
                cache.update(next_fetch=retry_at.isoformat(), retry_reason=retry_reason)
                write_state(self._store, key, cache)
                provider_result(self._store, provider, error=error, now=now)
            return retained()
        if self._store:
            write_state(self._store, key, {"fetched_at": now.isoformat(),
                         "next_fetch": next_fetch.isoformat(),
                         "retry_reason": None,
                         "points": {ts.isoformat(): value for ts, value in result.items()}})
            provider_result(self._store, provider, now=now,
                            coverage=[ts.isoformat() for ts in result])
        return result


def _parse_local_naive_to_utc(ts_str: str, timezone: str = "UTC") -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(ts_str)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        zone = ZoneInfo(timezone)
        # An offset-free ambiguous/nonexistent DST hour cannot identify an instant.
        if parsed.replace(tzinfo=zone, fold=0).utcoffset() != (
            parsed.replace(tzinfo=zone, fold=1).utcoffset()
        ):
            return None
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(dt.UTC)


def _clamp(value: float | None, lo: float, hi: float) -> float:
    if value is None:
        return 1.0
    return max(lo, min(hi, value))
