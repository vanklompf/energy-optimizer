from __future__ import annotations

import datetime as dt

from energy_optimizer.action_domain import ActionKind, ActionSample, ActionSpec, ActionStatus
from energy_optimizer.action_store import (
    create_for_interval,
    get_in_flight,
    record_sample,
    transition,
)
from energy_optimizer.config import Settings
from energy_optimizer.ha_client import ENTITY_EMS_MODE
from energy_optimizer.service import Service
from energy_optimizer.sigenergy_control import SigenergyController
from energy_optimizer.store import BatteryActionRow, PlanStep, Run, Store
from ha_emulator import EmulatedHa, ha_state


def _spec(start: dt.datetime) -> ActionSpec:
    return ActionSpec(
        interval_start=start,
        interval_end=start + dt.timedelta(minutes=15),
        source_run_id="run-1",
        kind=ActionKind.GRID_CHARGE,
        requested_power_kw=4.0,
        target_energy_kwh=1.0,
        cutoff_soc_pct=100.0,
    )


def test_interval_claim_is_durable_and_unique() -> None:
    store = Store(":memory:")
    store.create_all()
    start = dt.datetime(2026, 8, 26, 12, tzinfo=dt.UTC)
    with store.session() as session:
        first, created = create_for_interval(session, _spec(start))
        repeated, repeated_created = create_for_interval(session, _spec(start))
        assert created is True
        assert repeated_created is False
        assert repeated.action_id == first.action_id
        assert get_in_flight(session).action_id == first.action_id


def test_terminal_transition_requires_restoring_local() -> None:
    store = Store(":memory:")
    store.create_all()
    start = dt.datetime(2026, 8, 26, 12, tzinfo=dt.UTC)
    with store.session() as session:
        action, _ = create_for_interval(session, _spec(start))
        assert transition(
            session,
            action.action_id,
            expected=ActionStatus.QUEUED,
            target=ActionStatus.RESTORING_LOCAL,
            restore_terminal_status=ActionStatus.CANCELLED,
        )
        assert transition(
            session,
            action.action_id,
            expected=ActionStatus.RESTORING_LOCAL,
            target=ActionStatus.CANCELLED,
        )
        assert get_in_flight(session) is None


def test_action_energy_is_integrated_between_bounded_samples() -> None:
    store = Store(":memory:")
    store.create_all()
    start = dt.datetime(2026, 8, 26, 12, tzinfo=dt.UTC)
    with store.session() as session:
        action, _ = create_for_interval(session, _spec(start))
        record_sample(session, action.action_id, ActionSample(start, 50.0, 4.0))
        row = record_sample(
            session,
            action.action_id,
            ActionSample(start + dt.timedelta(seconds=30), 50.1, 4.0),
        )
        assert row.delivered_energy_kwh == 4.0 * 30.0 / 3600.0


async def test_local_plan_flows_create_no_action_and_issue_no_writes() -> None:
    settings = Settings(db=":memory:", mqtt_enabled=False)
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 26, 12, 5, tzinfo=dt.UTC)
    with store.session() as session:
        session.add(
            Run(
                run_id="local",
                ts=now,
                mode="dry_run",
                horizon_hours=8,
                known_price_hours=8,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="local",
                interval_start=now.replace(minute=0),
                dt_hours=0.25,
                planner_mode="LOCAL_MSC",
                battery_charge_kwh=0.5,
                battery_discharge_kwh=0.25,
            )
        )
    result = await service.control_battery(now)
    assert result["result"] == "local_steady"
    with store.session() as session:
        assert session.query(BatteryActionRow).count() == 0


async def test_planner_action_is_not_cross_cycle_ramp_limited_in_shadow() -> None:
    settings = Settings(
        db=":memory:",
        mqtt_enabled=False,
        battery_control_grid_charge_enabled=True,
        battery_capacity_kwh=18.08,
        battery_max_charge_kw=8.8,
        battery_max_discharge_kw=9.6,
        site_import_limit_kw=11.0,
        site_export_limit_kw=6.6,
        inverter_limit_kw=6.0,
    )
    store = Store(":memory:")
    store.create_all()
    service = Service(settings, store)
    now = dt.datetime(2026, 8, 26, 12, 5, tzinfo=dt.UTC)
    with store.session() as session:
        session.add(
            Run(
                run_id="grid",
                ts=now,
                mode="dry_run",
                horizon_hours=8,
                known_price_hours=8,
                status="ok",
            )
        )
        session.add(
            PlanStep(
                run_id="grid",
                interval_start=now.replace(minute=0),
                dt_hours=0.25,
                planner_mode="GRID_CHARGE",
                commanded_battery_kwh=1.0,
                battery_charge_kwh=1.0,
                grid_import_kwh=1.0,
            )
        )
    result = await service.control_battery(now)
    assert result["result"] == "shadow"
    assert result["requested_power_kw"] == 4.0


async def test_verified_local_fast_path_issues_no_writes() -> None:
    settings = Settings(
        db=":memory:",
        mqtt_enabled=False,
        battery_control_local_charge_limit_kw=8.8,
        battery_control_local_discharge_limit_kw=9.6,
        battery_control_local_charge_cutoff_pct=100.0,
    )
    states = {
        settings.battery_control_remote_ems_switch_entity: ha_state(
            settings.battery_control_remote_ems_switch_entity, "off"
        ),
        ENTITY_EMS_MODE: ha_state(ENTITY_EMS_MODE, "Maximum Self Consumption"),
        settings.battery_control_mode_select_entity: ha_state(
            settings.battery_control_mode_select_entity, "Standby",
        ),
    }
    for entity_id, value in (
        (settings.battery_control_charge_limit_entity, 8.8),
        (settings.battery_control_discharge_limit_entity, 9.6),
        (settings.battery_control_charge_cutoff_entity, 100.0),
        (settings.battery_control_discharge_cutoff_entity, 0.0),
    ):
        states[entity_id] = ha_state(entity_id, str(value))
    ha = EmulatedHa(states=states, number_register_ack_reliable=True)
    from ha_emulator import EmulatedPhysical, phys

    outcome = await SigenergyController(
        ha, settings, physical=EmulatedPhysical([phys(-0.3, grid_in=0.0)])
    ).fallback("steady_state")
    assert outcome.control.physical_verified is True
    assert ha.calls == []
