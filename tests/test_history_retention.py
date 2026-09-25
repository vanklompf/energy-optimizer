from __future__ import annotations

import datetime as dt
import sqlite3

from sqlalchemy import inspect, select

from energy_optimizer.action_domain import ActionKind, ActionSpec
from energy_optimizer.action_store import create_for_interval
from energy_optimizer.config import Settings
from energy_optimizer.service import Service
from energy_optimizer.store import (
    BatteryActionRow,
    BatteryCommandEvent,
    Forecast,
    PlanStep,
    Price,
    PstrykMeterInterval,
    Run,
    SchemaMetadata,
    SiteConfiguration,
    Store,
    Telemetry,
)


def test_cleanup_bounds_plans_but_keeps_actual_history() -> None:
    store = Store(":memory:")
    store.create_all()
    service = Service(Settings(db=":memory:", mqtt_enabled=False), store)
    now = dt.datetime(2026, 8, 28, tzinfo=dt.UTC)
    old = now - dt.timedelta(days=31)
    with store.session() as session:
        session.add(
            Telemetry(
                ts=old,
                soc_pct=50.0,
                pv_kw=1.0,
                load_kw=2.0,
                grid_import_kw=1.0,
                grid_export_kw=0.0,
                batt_charge_kw=0.0,
                batt_discharge_kw=0.0,
                stale=False,
            )
        )
        session.add(Price(interval_start=old, buy_gross=1.0, sell_gross=0.5, source="api"))
        session.add(
            PstrykMeterInterval(
                interval_start=old,
                interval_end=old + dt.timedelta(hours=1),
                import_kwh=1.0,
                export_kwh=0.0,
            )
        )
        session.add(
            Run(
                run_id="old-run",
                ts=old,
                mode="control",
                horizon_hours=24,
                known_price_hours=24,
                status="ok",
            )
        )
        session.add(PlanStep(run_id="old-run", interval_start=old, dt_hours=0.25))
        session.add(
            Forecast(
                run_id="old-run",
                interval_start=old,
                kind="pv",
                value=1.0,
                confidence="ok",
            )
        )
        create_for_interval(
            session,
            ActionSpec(
                interval_start=old,
                interval_end=old + dt.timedelta(minutes=15),
                source_run_id="old-run",
                kind=ActionKind.GRID_CHARGE,
                requested_power_kw=2.0,
                target_energy_kwh=0.5,
                cutoff_soc_pct=100.0,
            ),
        )
        session.add(
            BatteryCommandEvent(
                event_id="old-event",
                action_id=None,
                created_at=old,
                phase="RESTORE",
                reason="startup_reconcile",
                observed_state="LOCAL_MSC",
            )
        )

    service.cleanup_operational_history(now)

    with store.session() as session:
        assert session.get(Telemetry, old) is not None
        assert session.get(Price, old) is not None
        assert session.get(PstrykMeterInterval, old) is not None
        assert session.get(BatteryActionRow, session.scalar(select(BatteryActionRow.action_id)))
        assert session.get(BatteryCommandEvent, "old-event") is not None
        assert session.get(Run, "old-run") is None
        assert session.scalar(select(PlanStep)) is None
        assert session.scalar(select(Forecast)) is None


def test_site_configuration_is_recorded_only_when_values_change() -> None:
    store = Store(":memory:")
    store.create_all()
    settings = Settings(db=":memory:", mqtt_enabled=False)

    Service(settings, store)
    Service(settings, store)
    Service(settings.model_copy(update={"battery_capacity_kwh": 20.0}), store)

    with store.session() as session:
        rows = session.scalars(
            select(SiteConfiguration).order_by(SiteConfiguration.effective_at)
        ).all()
    assert len(rows) == 2
    assert '"battery_capacity_kwh":20.0' in rows[-1].values_json


def test_pre_versioned_database_is_recreated_cleanly(tmp_path) -> None:
    db = tmp_path / "legacy.sqlite"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE daily_reports (date TEXT PRIMARY KEY)")
    connection.execute("INSERT INTO daily_reports VALUES ('2026-08-01')")
    connection.commit()
    connection.close()

    store = Store(str(db))
    store.create_all()

    tables = set(inspect(store.engine).get_table_names())
    assert "daily_reports" not in tables
    assert "schema_metadata" in tables
    assert "telemetry" in tables


def test_version_one_database_adds_mode_plan_columns(tmp_path) -> None:
    db = tmp_path / "version-one.sqlite"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE schema_metadata (key VARCHAR(32) PRIMARY KEY, version INTEGER NOT NULL);
        INSERT INTO schema_metadata VALUES ('schema', 1);
        CREATE TABLE plan_steps (
            run_id VARCHAR(64) NOT NULL,
            interval_start DATETIME NOT NULL,
            dt_hours FLOAT NOT NULL,
            pv_to_load_kwh FLOAT NOT NULL DEFAULT 0,
            pv_to_battery_kwh FLOAT NOT NULL DEFAULT 0,
            pv_to_grid_kwh FLOAT NOT NULL DEFAULT 0,
            grid_to_load_kwh FLOAT NOT NULL DEFAULT 0,
            grid_to_battery_kwh FLOAT NOT NULL DEFAULT 0,
            battery_to_load_kwh FLOAT NOT NULL DEFAULT 0,
            battery_to_grid_kwh FLOAT NOT NULL DEFAULT 0,
            curtail_kwh FLOAT NOT NULL DEFAULT 0,
            soc_pct_end FLOAT NOT NULL DEFAULT 0,
            marginal_value FLOAT,
            ev_charge_kwh FLOAT NOT NULL DEFAULT 0,
            ev_planned_on BOOLEAN NOT NULL DEFAULT 0,
            PRIMARY KEY (run_id, interval_start)
        );
        INSERT INTO plan_steps (run_id, interval_start, dt_hours, grid_to_battery_kwh)
        VALUES ('old-plan', '2026-08-01 00:00:00', 0.25, 1.0);
        """
    )
    connection.commit()
    connection.close()

    store = Store(str(db))
    store.create_all()

    columns = {column["name"] for column in inspect(store.engine).get_columns("plan_steps")}
    assert {"planner_mode", "commanded_battery_kwh", "grid_import_kwh"} <= columns
    with store.session() as session:
        row = session.scalar(select(PlanStep).where(PlanStep.run_id == "old-plan"))
        assert row is not None
        assert row.planner_mode == "GRID_CHARGE"
        assert row.commanded_battery_kwh == 1.0
        assert session.get(SchemaMetadata, "schema").version == 6
    assert "capability_snapshot" in inspect(store.engine).get_table_names()


def test_version_two_database_adds_capability_cache(tmp_path) -> None:
    db = tmp_path / "version-two.sqlite"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE schema_metadata (key VARCHAR(32) PRIMARY KEY, version INTEGER NOT NULL);
        INSERT INTO schema_metadata VALUES ('schema', 2);
        """
    )
    connection.commit()
    connection.close()

    store = Store(str(db))
    store.create_all()

    assert "capability_snapshot" in inspect(store.engine).get_table_names()
    with store.session() as session:
        assert session.get(SchemaMetadata, "schema").version == 6


def test_version_three_database_adds_nullable_solver_provenance(tmp_path) -> None:
    db = tmp_path / "version-three.sqlite"
    connection = sqlite3.connect(db)
    connection.executescript(
        """
        CREATE TABLE schema_metadata (key VARCHAR(32) PRIMARY KEY, version INTEGER NOT NULL);
        INSERT INTO schema_metadata VALUES ('schema', 3);
        CREATE TABLE runs (
            run_id VARCHAR(64) PRIMARY KEY,
            ts DATETIME,
            mode VARCHAR(16),
            horizon_hours FLOAT,
            known_price_hours FLOAT,
            objective_pln FLOAT,
            status VARCHAR(16),
            reason TEXT,
            safety TEXT,
            solve_ms FLOAT
        );
        INSERT INTO runs (run_id, mode, horizon_hours, known_price_hours, status)
        VALUES ('historical', 'dry_run', 24, 24, 'ok');
        """
    )
    connection.commit()
    connection.close()

    store = Store(str(db))
    store.create_all()

    with store.session() as session:
        run = session.get(Run, "historical")
        assert run is not None
        assert run.solver_name is None
        assert run.termination_status is None
        assert run.incumbent_objective_pln is None
        assert session.get(SchemaMetadata, "schema").version == 6
