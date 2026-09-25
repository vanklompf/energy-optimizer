"""SQLite persistence via SQLAlchemy 2.0 (declarative).

Schema mirrors the design's storage section. Actual physical history is permanent;
``runs`` + ``plan_steps`` are bounded operational state. Timestamps are stored as
timezone-aware UTC datetimes.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy import (
    Text as SAText,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

SCHEMA_VERSION = 6


def utcnow() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


class Base(DeclarativeBase):
    pass


class SchemaMetadata(Base):
    __tablename__ = "schema_metadata"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer)


class Telemetry(Base):
    __tablename__ = "telemetry"

    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    soc_pct: Mapped[float | None] = mapped_column(Float)
    batt_charge_kw: Mapped[float | None] = mapped_column(Float)
    batt_discharge_kw: Mapped[float | None] = mapped_column(Float)
    pv_kw: Mapped[float | None] = mapped_column(Float)
    load_kw: Mapped[float | None] = mapped_column(Float)
    grid_import_kw: Mapped[float | None] = mapped_column(Float)
    grid_export_kw: Mapped[float | None] = mapped_column(Float)
    ems_mode: Mapped[str | None] = mapped_column(String(64))
    stale: Mapped[bool] = mapped_column(Boolean, default=False)


class EvTelemetry(Base):
    __tablename__ = "ev_telemetry"

    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    soc_pct: Mapped[float | None] = mapped_column(Float)
    charging_status: Mapped[str | None] = mapped_column(String(32))
    charging_active: Mapped[bool | None] = mapped_column(Boolean)
    switch_on: Mapped[bool | None] = mapped_column(Boolean)
    switch_changed: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    power_kw: Mapped[float | None] = mapped_column(Float)
    fault: Mapped[bool] = mapped_column(Boolean, default=False)
    stale: Mapped[bool] = mapped_column(Boolean, default=False)


class Price(Base):
    __tablename__ = "prices"

    interval_start: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    tge: Mapped[float | None] = mapped_column(Float)
    service: Mapped[float | None] = mapped_column(Float)
    distribution: Mapped[float | None] = mapped_column(Float)
    excise: Mapped[float | None] = mapped_column(Float)
    vat: Mapped[float | None] = mapped_column(Float)
    base: Mapped[float | None] = mapped_column(Float)
    buy_gross: Mapped[float | None] = mapped_column(Float)
    full_price: Mapped[float | None] = mapped_column(Float)
    sell_gross: Mapped[float | None] = mapped_column(Float)
    is_cheap: Mapped[bool | None] = mapped_column(Boolean)
    is_expensive: Mapped[bool | None] = mapped_column(Boolean)
    source: Mapped[str] = mapped_column(String(16), default="api")  # api | forecast
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PstrykMeterInterval(Base):
    """Settled energy measured by Pstryk's billing meter for one interval."""

    __tablename__ = "pstryk_meter_intervals"

    interval_start: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    interval_end: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    import_kwh: Mapped[float] = mapped_column(Float)
    export_kwh: Mapped[float] = mapped_column(Float)
    balance_kwh: Mapped[float | None] = mapped_column(Float)
    resolution: Mapped[str] = mapped_column(String(16), default="hour")
    source: Mapped[str] = mapped_column(String(16), default="pstryk")
    fetched_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Forecast(Base):
    __tablename__ = "forecasts"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interval_start: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    kind: Mapped[str] = mapped_column(
        String(16), primary_key=True
    )  # pv|pv_raw|load|price_buy|price_sell
    value: Mapped[float] = mapped_column(Float)
    confidence: Mapped[str] = mapped_column(String(16), default="ok")


class Run(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    mode: Mapped[str] = mapped_column(String(16))
    horizon_hours: Mapped[float] = mapped_column(Float)
    known_price_hours: Mapped[float] = mapped_column(Float)
    objective_pln: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16))  # ok|blocked|low_confidence
    reason: Mapped[str | None] = mapped_column(SAText)
    safety: Mapped[str | None] = mapped_column(SAText)
    solve_ms: Mapped[float | None] = mapped_column(Float)
    solver_name: Mapped[str | None] = mapped_column(String(64))
    termination_status: Mapped[str | None] = mapped_column(String(32))
    solution_status: Mapped[str | None] = mapped_column(String(64))
    solver_version: Mapped[str | None] = mapped_column(String(64))
    configured_time_limit_seconds: Mapped[float | None] = mapped_column(Float)
    incumbent_objective_pln: Mapped[float | None] = mapped_column(Float)
    best_bound_pln: Mapped[float | None] = mapped_column(Float)
    gap: Mapped[float | None] = mapped_column(Float)


class PlanStep(Base):
    __tablename__ = "plan_steps"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interval_start: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    dt_hours: Mapped[float] = mapped_column(Float)
    planner_mode: Mapped[str] = mapped_column(String(16), default="LOCAL_MSC")
    commanded_battery_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    battery_charge_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    battery_discharge_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    grid_import_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    grid_export_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    soc_kwh_end: Mapped[float] = mapped_column(Float, default=0.0)
    expected_cost_pln: Mapped[float] = mapped_column(Float, default=0.0)
    reason_codes: Mapped[str | None] = mapped_column(SAText)
    # Retained for the lifetime of existing SQLite databases. New planner code does not
    # infer or expose these source-attribution columns.
    pv_to_load_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    pv_to_battery_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    pv_to_grid_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    grid_to_load_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    grid_to_battery_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    battery_to_load_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    battery_to_grid_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    curtail_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    soc_pct_end: Mapped[float] = mapped_column(Float, default=0.0)
    marginal_value: Mapped[float | None] = mapped_column(Float)
    ev_charge_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    ev_planned_on: Mapped[bool] = mapped_column(Boolean, default=False)


class EvControlStatus(Base):
    __tablename__ = "ev_control_status"

    key: Mapped[str] = mapped_column(String(16), primary_key=True, default="current")
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    desired_on: Mapped[bool] = mapped_column(Boolean)
    planned_on: Mapped[bool | None] = mapped_column(Boolean)
    action: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(SAText)


class ControllerStateRow(Base):
    """Singleton controller state including lockout. key always ``current``."""

    __tablename__ = "controller_state"

    key: Mapped[str] = mapped_column(String(16), primary_key=True, default="current")
    state: Mapped[str] = mapped_column(String(32), default="DISARMED")
    lockout_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    lockout_reason: Mapped[str | None] = mapped_column(SAText)
    last_fallback_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_fallback_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    last_heartbeat_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ControllerLease(Base):
    """Single-owner lease for one site/target key."""

    __tablename__ = "controller_lease"

    target_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    acquired_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    renewed_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class BatteryActionRow(Base):
    """Durable action lifecycle and physical command audit for one interval."""

    __tablename__ = "battery_actions"
    __table_args__ = (
        UniqueConstraint("interval_start", name="uq_battery_actions_interval_start"),
    )

    action_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interval_start: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    interval_end: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    # Planning rows are operational and expire; this identifier remains useful context
    # without making permanent action history depend on retained plans.
    source_run_id: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), default="QUEUED", index=True)
    requested_power_kw: Mapped[float] = mapped_column(Float)
    target_energy_kwh: Mapped[float] = mapped_column(Float)
    cutoff_soc_pct: Mapped[float] = mapped_column(Float)
    delivered_energy_kwh: Mapped[float] = mapped_column(Float, default=0.0)
    initial_soc_pct: Mapped[float | None] = mapped_column(Float)
    last_soc_pct: Mapped[float | None] = mapped_column(Float)
    last_power_kw: Mapped[float | None] = mapped_column(Float)
    last_sample_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    restore_terminal_status: Mapped[str | None] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(SAText)
    failure_reason: Mapped[str | None] = mapped_column(SAText)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    active_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    restore_started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    terminal_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    intent_json: Mapped[str | None] = mapped_column(SAText)
    authorization_allowed: Mapped[bool | None] = mapped_column(Boolean)
    blockers_json: Mapped[str | None] = mapped_column(SAText)
    observed_state: Mapped[str | None] = mapped_column(String(32))
    physical_json: Mapped[str | None] = mapped_column(SAText)
    error_code: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[float | None] = mapped_column(Float)


class BatteryNotificationPeriod(Base):
    """The currently announced continuous operation, independent of slot actions."""

    __tablename__ = "battery_notification_period"

    key: Mapped[str] = mapped_column(String(16), primary_key=True, default="current")
    kind: Mapped[str] = mapped_column(String(24))
    action_id: Mapped[str] = mapped_column(String(64))
    planned_end: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    interval_end: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))


class BatteryCommandEvent(Base):
    """Append-only evidence for every Remote EMS command transaction."""

    __tablename__ = "battery_command_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    action_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    phase: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(SAText)
    observed_state: Mapped[str | None] = mapped_column(String(32))
    physical_json: Mapped[str | None] = mapped_column(SAText)
    error_code: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[float | None] = mapped_column(Float)


class SiteConfiguration(Base):
    """Effective physical/economic assumptions, recorded only when they change."""

    __tablename__ = "site_configurations"

    effective_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, default=utcnow
    )
    config_hash: Mapped[str] = mapped_column(String(64))
    values_json: Mapped[str] = mapped_column(SAText)


class CapabilitySnapshotRow(Base):
    """Last valid accepted equipment discovery; unavailable reads never replace it."""

    __tablename__ = "capability_snapshot"

    key: Mapped[str] = mapped_column(String(16), primary_key=True, default="accepted")
    fingerprint: Mapped[str] = mapped_column(String(64))
    snapshot_json: Mapped[str] = mapped_column(SAText)
    accepted_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OperationalState(Base):
    """Restart-safe provider cache/health and active diagnostic episodes."""

    __tablename__ = "operational_state"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload: Mapped[str] = mapped_column(SAText)


class OperationalEvent(Base):
    """Sanitized exceptional operational events, independent of raw logs."""

    __tablename__ = "operational_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[str] = mapped_column(SAText)


class Store:
    """Owns the SQLAlchemy engine and session factory for a single SQLite database."""

    def __init__(self, db_path: str, echo: bool = False) -> None:
        self.db_path = db_path
        self.engine = _make_engine(db_path, echo=echo)
        self._session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        tables = set(inspect(self.engine).get_table_names())
        if tables and "schema_metadata" not in tables:
            # One intentional clean break from the pre-history-ledger schema. The
            # application owns this SQLite file and existing records are disposable.
            legacy = MetaData()
            legacy.reflect(bind=self.engine)
            legacy.drop_all(bind=self.engine)
        Base.metadata.create_all(self.engine)
        with self.session() as session:
            metadata = session.get(SchemaMetadata, "schema")
            if metadata is None:
                metadata = SchemaMetadata(key="schema", version=SCHEMA_VERSION)
                session.add(metadata)
            elif metadata.version == 1:
                _migrate_v1_to_v2(session)
                metadata.version = 2
            if metadata.version == 2:
                # Base.metadata.create_all above creates the additive singleton table.
                metadata.version = 3
            if metadata.version == 3:
                _migrate_v3_to_v4(session)
                metadata.version = 4
            if metadata.version == 4:
                # create_all adds the notification singleton without changing history.
                metadata.version = 5
            if metadata.version == 5:
                # Additive diagnostic tables; preserve all existing action/plan history.
                metadata.version = 6
            if metadata.version != SCHEMA_VERSION:
                raise RuntimeError(
                    f"unsupported database schema {metadata.version}; expected {SCHEMA_VERSION}"
                )

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    @contextmanager
    def diagnostic_session(self) -> Iterator[Session]:
        """Diagnostic writes must not spend control deadlines waiting for a DB writer."""
        with self.engine.connect() as connection:
            previous = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
            connection.exec_driver_sql("PRAGMA busy_timeout=0")
            connection.commit()
            try:
                with Session(bind=connection, expire_on_commit=False) as session:
                    try:
                        yield session
                        session.commit()
                    except Exception:
                        session.rollback()
                        raise
            finally:
                connection.exec_driver_sql(f"PRAGMA busy_timeout={previous}")
                connection.commit()


def _migrate_v1_to_v2(session: Session) -> None:
    """Add mode-level plan columns while retaining historical flow columns."""
    additions = (
        "planner_mode VARCHAR(16) NOT NULL DEFAULT 'LOCAL_MSC'",
        "commanded_battery_kwh FLOAT NOT NULL DEFAULT 0.0",
        "battery_charge_kwh FLOAT NOT NULL DEFAULT 0.0",
        "battery_discharge_kwh FLOAT NOT NULL DEFAULT 0.0",
        "grid_import_kwh FLOAT NOT NULL DEFAULT 0.0",
        "grid_export_kwh FLOAT NOT NULL DEFAULT 0.0",
        "soc_kwh_end FLOAT NOT NULL DEFAULT 0.0",
        "expected_cost_pln FLOAT NOT NULL DEFAULT 0.0",
        "reason_codes TEXT",
    )
    existing = {
        row[1] for row in session.execute(text("PRAGMA table_info(plan_steps)")).all()
    }
    for definition in additions:
        column = definition.split()[0]
        if column not in existing:
            session.execute(text(f"ALTER TABLE plan_steps ADD COLUMN {definition}"))
    config_row = session.execute(
        text("SELECT values_json FROM site_configurations ORDER BY effective_at DESC LIMIT 1")
    ).scalar_one_or_none()
    config: dict[str, float] = json.loads(config_row) if config_row else {}
    eta = math.sqrt(float(config.get("battery_round_trip_efficiency", 1.0)))
    capacity = float(config.get("battery_capacity_kwh", 0.0))
    session.execute(
        text(
            """
            UPDATE plan_steps SET
                planner_mode = CASE
                    WHEN grid_to_battery_kwh > 0 THEN 'GRID_CHARGE'
                    WHEN battery_to_grid_kwh > 0 THEN 'EXPORT'
                    ELSE 'LOCAL_MSC'
                END,
                commanded_battery_kwh = CASE
                    WHEN grid_to_battery_kwh > 0 THEN grid_to_battery_kwh
                    WHEN battery_to_grid_kwh > 0
                        THEN battery_to_load_kwh + battery_to_grid_kwh
                    ELSE 0
                END,
                battery_charge_kwh = pv_to_battery_kwh + grid_to_battery_kwh,
                battery_discharge_kwh = battery_to_load_kwh + battery_to_grid_kwh,
                grid_import_kwh = grid_to_load_kwh + grid_to_battery_kwh / :eta,
                grid_export_kwh = pv_to_grid_kwh + battery_to_grid_kwh * :eta,
                soc_kwh_end = soc_pct_end * :capacity / 100.0
            """
        ),
        {"eta": eta, "capacity": capacity},
    )


def _migrate_v3_to_v4(session: Session) -> None:
    """Add nullable solver provenance without rewriting historical runs."""
    additions = (
        "solver_name VARCHAR(64)",
        "termination_status VARCHAR(32)",
        "solution_status VARCHAR(64)",
        "solver_version VARCHAR(64)",
        "configured_time_limit_seconds FLOAT",
        "incumbent_objective_pln FLOAT",
        "best_bound_pln FLOAT",
        "gap FLOAT",
    )
    existing = {row[1] for row in session.execute(text("PRAGMA table_info(runs)")).all()}
    if not existing:
        return
    for definition in additions:
        column = definition.split()[0]
        if column not in existing:
            session.execute(text(f"ALTER TABLE runs ADD COLUMN {definition}"))

def _make_engine(db_path: str, echo: bool = False) -> Engine:
    connect_args = {"check_same_thread": False, "timeout": 30}
    if db_path == ":memory:":
        # A shared in-memory DB must reuse a single connection or each session sees an
        # empty database. StaticPool keeps one connection alive for the engine's lifetime.
        from sqlalchemy.pool import StaticPool

        engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            echo=echo,
            future=True,
            connect_args=connect_args,
            poolclass=StaticPool,
        )
    else:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            f"sqlite+pysqlite:///{db_path}",
            echo=echo,
            future=True,
            connect_args=connect_args,
        )
    _apply_sqlite_pragmas(engine)
    return engine


def _apply_sqlite_pragmas(engine: Engine) -> None:
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_conn, _record) -> None:  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
