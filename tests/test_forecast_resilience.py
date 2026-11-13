import datetime as dt
import json

import httpx
import pytest
from sqlalchemy import select

from energy_optimizer.battery_control import ControlDirection
from energy_optimizer.forecast.pv import PvForecaster
from energy_optimizer.service import Service
from energy_optimizer.store import Forecast, Price, Run, Telemetry
from test_battery_control_loop import _service, _settings


@pytest.mark.parametrize("age_seconds,missing_hour,confidence", [
    (3600, False, "ok"),
    (3601, False, "cached"),
    (21600, False, "cached"),
    (21601, False, None),
    (7200, True, "low_confidence"),
])
@pytest.mark.parametrize("stale_live", [False, True])
async def test_retained_forecast_admission_keeps_live_guards(
    monkeypatch, age_seconds, missing_hour, confidence, stale_live,
):
    now = dt.datetime(2026, 9, 26, 11, tzinfo=dt.UTC)
    settings = _settings().model_copy(update={
        "mode": "control", "battery_control_enabled": True,
        "ha_token": "dummy", "optimise_min_price_hours": 0,
    })
    service: Service = _service(settings)
    clock = [now - dt.timedelta(seconds=age_seconds)]
    monkeypatch.setattr("energy_optimizer.forecast.pv.utcnow", lambda: clock[0])
    monkeypatch.setattr("energy_optimizer.service.utcnow", lambda: now)
    calls = []

    def response(request):
        calls.append(request)
        if len(calls) > 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"result": {
            (now + dt.timedelta(hours=i)).isoformat(): 0
            for i in range(3 if missing_hour else 4)
        }})

    def load_forecast(_now, grid):
        return ({start: 0.5 * hours for start, hours in grid}, "ok",
                {start: "ok" for start, _ in grid}, {})

    async def watchdog(*args): return True, "ok"

    monkeypatch.setattr(service, "_load_forecast_map", load_forecast)
    monkeypatch.setattr(service, "_watchdog_health", watchdog)
    with service.store.session() as session:
        session.add(Telemetry(
            ts=now, soc_pct=30, batt_charge_kw=0, batt_discharge_kw=0,
            pv_kw=0, load_kw=0.5, grid_import_kw=0.5, grid_export_kw=0,
            stale=stale_live,
        ))
        for i in range(4):
            session.add(Price(
                interval_start=now + dt.timedelta(hours=i),
                buy_gross=0.1 if i == 0 else 2, full_price=0.1 if i == 0 else 2,
                sell_gross=0.05 if i == 0 else 1, source="api",
            ))
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        async with PvForecaster(settings.pv_lat, settings.pv_lon, settings.pv_planes,
                                timezone=settings.tz, store=service.store, client=client) as pv:
            assert await pv.forecast()  # Warm only a validated forecast.
        clock[0] = now

        class CachedForecaster(PvForecaster):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, client=client, **kwargs)

        monkeypatch.setattr("energy_optimizer.planning.PvForecaster", CachedForecaster)
        run_id = await service.run_optimise()

    actionable = confidence in {"ok", "cached"} and not stale_live
    with service.store.session() as session:
        run = session.get(Run, run_id)
        assert run.status == ("ok" if actionable else "blocked" if stale_live else "low_confidence")
        safety = json.loads(run.safety)
        assert safety["forecast_diagnostics"]["pv"]["confidence"] == confidence
        if confidence == "cached":
            assert any("economic confidence reduced" in warning for warning in safety["warnings"])
            assert all(row.confidence == "cached" for row in session.scalars(
                select(Forecast).where(Forecast.run_id == run_id, Forecast.kind == "pv")
            ))
    if not actionable:
        with pytest.raises(ValueError, match="not actionable"):
            service.build_battery_control_intent(now)
        return
    intent, source_run, interval_start, age = service.build_battery_control_intent(now)
    assert intent.direction is ControlDirection.CHARGE
    report, _ = await service._evaluate_battery_authorization(
        intent, now=now, interval_start=interval_start, plan_age=age,
        lease_held=True, shadow=False, source_run_id=source_run,
    )
    assert report.control_authorized
