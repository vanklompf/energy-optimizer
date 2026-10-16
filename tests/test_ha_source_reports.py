"""HA's cached REST State JSON is not authoritative for unchanged report times."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import httpx
import pytest
from jinja2 import Environment

from energy_optimizer.ha_client import (
    ENTITY_BATTERY_POWER,
    ENTITY_EMS_MODE,
    ENTITY_GRID_IMPORT_POWER,
    HaClient,
    HaError,
)
from energy_optimizer.sigenergy_control import SigenergyController
from test_sigenergy_control import _settings


def source_state(entity_id, value, *, reported_at):
    old = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)
    return SimpleNamespace(
        entity_id=entity_id, state=value, attributes={}, last_updated=old,
        last_changed=old, last_reported=reported_at,
    )


def render_request(request, states):
    assert request.method == "POST"
    assert request.url.path == "/api/template"
    payload = json.loads(request.content)
    assert set(payload) == {"template"}
    return httpx.Response(200, text=Environment().from_string(payload["template"]).render(
        states=states,
    ))


async def test_batch_reads_native_report_time_without_using_cached_state_dict():
    report = dt.datetime.now(dt.UTC)
    state = source_state(ENTITY_BATTERY_POWER, "0.0", reported_at=report)
    # Match the installed HA cache defect: serialized last_reported stays old,
    # while the actual State receives new successful unchanged source reports.
    state.as_dict = lambda: {"last_reported": state.last_updated.isoformat()}
    calls = []

    def respond(request):
        calls.append(request)
        return render_request(request, {ENTITY_BATTERY_POWER: state})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        async with HaClient("http://ha.local:8123", "dummy", client=transport) as ha:
            result = await ha.get_states([ENTITY_BATTERY_POWER, "sensor.absent"])
    observed = result[ENTITY_BATTERY_POWER]
    assert observed.as_float() == 0
    assert observed.last_reported == report
    assert observed.last_updated == state.last_updated
    assert observed.last_reported.isoformat() != state.as_dict()["last_reported"]
    assert result["sensor.absent"] is None
    assert len(calls) == 1


async def test_batch_keeps_control_metadata_without_serializing_vehicle_datetime_attributes():
    now = dt.datetime.now(dt.UTC)
    vehicle = source_state("sensor.vehicle_soc", "38", reported_at=now)
    vehicle.attributes = {"unit_of_measurement": "%", "last_seen": now}
    control = source_state("select.mode", "Standby", reported_at=now)
    control.attributes = {"options": ["Standby", "Maximum Self Consumption"]}
    limit = source_state("number.limit", "5", reported_at=now)
    limit.attributes = {"min": 0, "max": 10, "step": 0.1, "unit_of_measurement": "kW"}
    states = {state.entity_id: state for state in (vehicle, control, limit)}

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: render_request(request, states),
    )) as transport:
        async with HaClient("http://ha.local:8123", "dummy", client=transport) as ha:
            observed = await ha.get_states(list(states))
    assert observed[vehicle.entity_id].as_float() == 38
    assert observed[vehicle.entity_id].attributes["unit_of_measurement"] == "%"
    assert "last_seen" not in observed[vehicle.entity_id].attributes
    assert observed[control.entity_id].attributes["options"] == control.attributes["options"]
    assert observed[limit.entity_id].attributes == {"options": None, **limit.attributes}


@pytest.mark.parametrize("reports", ["advancing", "frozen", "pre_request", "missing", "future"])
async def test_real_controller_counts_source_reports_not_template_requests(reports):
    settings = _settings().model_copy(update={
        "battery_control_physical_verify_timeout_seconds": 0.2,
    })
    read_count = 0
    first_report = None
    old = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)
    calls = []

    def respond(request):
        nonlocal read_count, first_report
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/template":
            read_count += 1
            now = dt.datetime.now(dt.UTC)
            if first_report is None:
                first_report = now
            # Even the successful path sees a repeated report before advancing.
            source = first_report if reports == "frozen" or read_count <= 2 else now
            if reports == "pre_request":
                source = old
            elif reports == "missing":
                source = None
            elif reports == "future":
                source = now + dt.timedelta(minutes=1)
            return render_request(request, {
                ENTITY_BATTERY_POWER: source_state(ENTITY_BATTERY_POWER, "0.0", reported_at=source),
                ENTITY_GRID_IMPORT_POWER: source_state(
                    ENTITY_GRID_IMPORT_POWER, "0.2", reported_at=now,
                ),
            })
        entity = request.url.path.removeprefix("/api/states/")
        assert request.method == "GET"
        assert entity in (settings.battery_control_remote_ems_switch_entity, ENTITY_EMS_MODE)
        return httpx.Response(200, json={
            "entity_id": entity,
            "state": "Maximum Self Consumption" if entity == ENTITY_EMS_MODE else "off",
            "attributes": {}, "last_updated": old.isoformat(),
        })

    async def sleep(_seconds):
        await asyncio.sleep(0.001)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        async with HaClient("http://ha.local:8123", "dummy", client=transport) as ha:
            controller = SigenergyController(ha, settings, sleep=sleep)
            verified = await controller._wait_local_after_fallback(cancel_event=None)
    assert verified is (reports == "advancing")
    if reports == "advancing":
        assert read_count == 4
        assert controller._timeline[-1]["samples"] == 3
        assert controller._timeline[-1]["battery_kw"] == 0
    elif reports == "frozen":
        assert read_count > 1
        assert controller._timeline[-1]["samples"] == 1
    else:
        assert controller._timeline[-1]["samples"] == 0
    assert all("/api/services/" not in path for _, path in calls)


@pytest.mark.parametrize("failure", ["http", "invalid_json", "wrong_shape"])
async def test_template_failure_is_bounded_and_does_not_fall_back_to_cached_rest(failure):
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.path == "/api/template"
        if failure == "http":
            return httpx.Response(503)
        if failure == "invalid_json":
            return httpx.Response(200, text="not json")
        return httpx.Response(200, json={"last_reported": "not a list"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        async with HaClient("http://ha.local:8123", "dummy", client=transport, max_retries=2) as ha:
            with pytest.raises(HaError):
                await ha.get_states([ENTITY_BATTERY_POWER])
    assert len(calls) == 2
