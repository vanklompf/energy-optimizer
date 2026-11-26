"""Application configuration via Pydantic Settings.

All configuration comes from environment variables (prefix ``EO_``) or an env file.
Nothing is read from anywhere else; this module is the single source of truth for
runtime configuration and derived constants (e.g. one-way efficiencies).
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Exact Remote EMS option strings from docs/sigenergy-control-contract.md.
SIGENERGY_MODE_PCS_REMOTE_CONTROL = "PCS Remote Control"
SIGENERGY_MODE_STANDBY = "Standby"
SIGENERGY_MODE_MAXIMUM_SELF_CONSUMPTION = "Maximum Self Consumption"
SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST = "Command Charging (Grid First)"
SIGENERGY_MODE_COMMAND_CHARGING_PV_FIRST = "Command Charging (PV First)"
SIGENERGY_MODE_COMMAND_DISCHARGING_PV_FIRST = "Command Discharging (PV First)"
SIGENERGY_MODE_COMMAND_DISCHARGING_ESS_FIRST = "Command Discharging (ESS First)"
SIGENERGY_MODE_V2G = "V2G"
SIGENERGY_MODE_UNKNOWN = "Unknown"

# Native/off-grid operation may use the battery down to displayed empty.
# BMS protection is independent; this is not the operating or backup reserve.
SIGENERGY_NATIVE_DISCHARGE_CUTOFF_PCT = 0.0

SIGENERGY_KNOWN_MODES: frozenset[str] = frozenset(
    {
        SIGENERGY_MODE_PCS_REMOTE_CONTROL,
        SIGENERGY_MODE_STANDBY,
        SIGENERGY_MODE_MAXIMUM_SELF_CONSUMPTION,
        SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST,
        SIGENERGY_MODE_COMMAND_CHARGING_PV_FIRST,
        SIGENERGY_MODE_COMMAND_DISCHARGING_PV_FIRST,
        SIGENERGY_MODE_COMMAND_DISCHARGING_ESS_FIRST,
        SIGENERGY_MODE_V2G,
        SIGENERGY_MODE_UNKNOWN,
    }
)

# Modes PvOpti may select. Unknown / PCS / V2G remain forbidden.
SIGENERGY_SELECTABLE_MODES: frozenset[str] = frozenset(
    {
        SIGENERGY_MODE_STANDBY,
        SIGENERGY_MODE_MAXIMUM_SELF_CONSUMPTION,
        SIGENERGY_MODE_COMMAND_CHARGING_GRID_FIRST,
        SIGENERGY_MODE_COMMAND_CHARGING_PV_FIRST,
        SIGENERGY_MODE_COMMAND_DISCHARGING_PV_FIRST,
        SIGENERGY_MODE_COMMAND_DISCHARGING_ESS_FIRST,
    }
)

# Command modes that physically discharge the battery. Export and discharge-to-load
# are the same family of inverter command; only the expected grid flow differs.
SIGENERGY_DISCHARGE_MODES: frozenset[str] = frozenset(
    {
        SIGENERGY_MODE_COMMAND_DISCHARGING_PV_FIRST,
        SIGENERGY_MODE_COMMAND_DISCHARGING_ESS_FIRST,
    }
)

class PvPlane(BaseModel):
    """A single PV array plane used by Forecast.Solar (lat/lon live on Settings)."""

    peak_kwp: float
    tilt: float = Field(ge=0, le=90, description="declination from horizontal, degrees")
    azimuth: float = Field(
        default=0.0,
        description="degrees from south; -90=east, 0=south, 90=west (Forecast.Solar convention)",
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="EO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Notifications ---
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str = ""

    # --- General ---
    mode: Literal["dry_run", "control"] = "dry_run"
    tz: str = "Europe/Warsaw"
    db: str = "/data/energy_optimizer.sqlite"
    http_host: str = "0.0.0.0"
    http_port: int = 8320
    log_level: str = "INFO"

    # --- Home Assistant ---
    ha_url: str = "http://homeassistant.local:8123"
    ha_token: str = ""
    ha_verify_ssl: bool = True
    capability_rated_capacity_entity: str = "sensor.sigen_plant_rated_energy_capacity"
    capability_rated_charge_entity: str = "sensor.sigen_plant_ess_rated_charging_power"
    capability_rated_discharge_entity: str = "sensor.sigen_plant_ess_rated_discharging_power"

    # --- Pstryk ---
    pstryk_api_key: str = ""
    pstryk_base_url: str = "https://api.pstryk.pl"
    pstryk_history_bootstrap_days: int = 28
    pstryk_meter_history_bootstrap_days: int = 28
    telemetry_history_bootstrap_days: int = 28

    # --- MQTT ---
    mqtt_enabled: bool = True
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    mqtt_tls: bool = False
    mqtt_discovery_prefix: str = "homeassistant"
    mqtt_node_id: str = "energy_optimizer"
    mqtt_client_id: str = "energy_optimizer"

    # --- Battery / site ---
    # One optional site value per discoverable rating: a ceiling when discovery is
    # available and an explicit fallback when it is not. Site values belong in deployment
    # inventory, not application defaults.
    battery_capacity_kwh: float | None = Field(default=None, gt=0)
    battery_max_charge_kw: float | None = Field(default=None, gt=0)
    battery_max_discharge_kw: float | None = Field(default=None, gt=0)
    # Displayed usable-empty and the control minimum are fixed at zero; the BMS
    # owns physical protection. Only the planner operating reserve is configurable.
    battery_soc_min_pct: float = 15.0
    battery_soc_max_pct: float = 100.0
    battery_round_trip_efficiency: float = 0.90
    degradation_cost_pln_per_kwh: float = 0.05

    site_import_limit_kw: float | None = Field(default=None, gt=0)
    site_export_limit_kw: float | None = Field(default=None, gt=0)
    export_operating_margin_pct: float = Field(default=0.0, ge=0, lt=100, allow_inf_nan=False)
    inverter_limit_kw: float | None = Field(default=None, gt=0)

    # --- Pricing model ---
    import_price_adjustment_pln_kwh: float = 0.0

    # --- Optimiser margins ---
    # GRID_CHARGE / EXPORT feasibility uses battery_control_grid_charge_enabled
    # and battery_export_enabled (same flags as actuation of those modes).
    minimum_export_spread_pln_kwh: float = 0.30
    grid_charge_margin_pln_kwh: float = 0.30
    # Energy still stored when the horizon ends. Leaving this at zero makes the solver
    # value it at nothing, and because the horizon ends at Pstryk's publication edge —
    # as little as ~10 h out — that is a standing incentive to empty the battery toward
    # that edge. Zero now means "derive it from the horizon's own prices" (see
    # `terminal_salvage_price`); set a positive value to pin it explicitly.
    terminal_soc_salvage_pln_kwh: float = 0.0
    terminal_soc_salvage_auto: bool = True
    # Upper bound on the price window fetched for a plan, not the planning horizon
    # itself. Pstryk is the sole price source and intervals exist only where it has
    # published, so the effective horizon is its coverage: roughly 10 h just before
    # the day-ahead publication and up to ~34 h just after. This bound is kept above
    # that peak so a published price is never discarded.
    optimise_horizon_hours: int = 48
    # Pstryk's day-ahead cycle always leaves at least this much forward coverage.
    # Dropping below it means publication or the fetch job is failing, which is a real
    # plan-quality problem — unlike the horizon simply being shorter in the morning.
    optimise_min_price_hours: float = Field(default=8.0, ge=0)
    step_minutes: int = 15

    # --- EV / PHEV flexible load and Home Assistant relay control ---
    # Control stays opt-in. Override entity IDs in deployment config for the real site.
    ev_control_enabled: bool = False
    ev_switch_entity: str = "switch.ev_charger"
    ev_power_entity: str = "sensor.ev_charger_power"
    ev_soc_entity: str = "sensor.ev_state_of_charge"
    ev_charging_status_entity: str = "sensor.ev_charging_status"
    ev_charging_active_entity: str = "binary_sensor.ev_charging_active"
    ev_charge_to_100_entity: str = "input_boolean.ev_charge_to_100_once"
    # Hard interlock: EV relay control is permitted only while this entity reads
    # exactly "On Grid". Unknown/unavailable/off-grid states fail closed.
    ev_grid_connection_entity: str = "sensor.sigen_plant_grid_connection_status"
    ev_grid_connection_max_sample_age_seconds: float = Field(default=120.0, ge=0)
    ev_unplugged_status: str = "3"
    ev_expected_absence_minutes: float = Field(default=30.0, ge=0, allow_inf_nan=False)
    ev_start_charging_statuses: list[str] = Field(default_factory=lambda: ["2"])
    ev_active_charging_statuses: list[str] = Field(
        default_factory=lambda: ["0", "1", "2", "5", "6", "9", "10", "11", "12", "13", "14", "15"]
    )
    ev_fault_entities: list[str] = Field(
        default_factory=lambda: [
            "binary_sensor.ev_charger_overheating",
            "binary_sensor.ev_charger_overpowering",
            "binary_sensor.ev_charger_overcurrent",
            "binary_sensor.ev_charger_overvoltage",
        ]
    )
    ev_capacity_kwh: float = 10.9
    ev_charge_power_kw: float = 1.8
    ev_charge_efficiency: float = 0.90
    ev_morning_target_soc_pct: float = Field(default=100.0, ge=0, le=100, allow_inf_nan=False)
    ev_minimum_target_soc_pct: float = 50.0
    ev_departure_hour: int = 9
    ev_readiness_start_hour: int = Field(default=9, ge=0, le=23)
    ev_readiness_end_hour: int = Field(default=18, ge=1, le=24)
    # Value per kWh stored in the car; the upper band tapers the willingness to pay.
    ev_optional_value_pln_kwh: float = Field(default=1.0, ge=0, le=10)
    ev_full_value_pln_kwh: float = Field(default=0.7, ge=0, le=10)
    ev_early_value_pln_kwh_hour: float = Field(default=0.002, ge=0, le=0.1)
    ev_min_on_minutes: int = 5
    ev_min_off_minutes: int = 5
    ev_power_start_grace_minutes: int = 5
    ev_min_charging_power_kw: float = 0.1
    # Shelly relay state can propagate slowly through weak garage Wi-Fi.
    ev_relay_settle_seconds: float = Field(default=5.0, ge=0, le=60)
    ev_relay_verify_interval_seconds: float = Field(default=2.0, gt=0, le=30)
    ev_relay_verify_timeout_seconds: float = Field(default=30.0, ge=1, le=120)
    ev_relay_failure_backoff_minutes: int = Field(default=30, ge=1, le=1440)
    # Only this conservative fraction of same-day forecast surplus backs optional EV energy.
    ev_forecast_surplus_factor: float = Field(default=0.8, ge=0, le=1)
    # Opportunistic EV charging requires the house battery to still be projected to
    # reach this SoC by the end of the current optimisation horizon.
    ev_battery_full_soc_pct: float = Field(default=95.0, ge=50.0, le=100.0)

    # --- Stationary battery control ---
    # Live writes require mode=control and battery_control_enabled. Direction
    # flags also decide whether the planner may select GRID_CHARGE / EXPORT.
    # dry_run with a direction flag on still only records shadow intents.
    battery_control_enabled: bool = False
    battery_control_grid_charge_enabled: bool = False
    # Field authorization is independent of selecting a strategy. Never auto-promote.
    battery_control_charge_strategy: Literal["legacy_grid_first", "pv_first"] = "legacy_grid_first"
    battery_control_pv_first_verified: bool = False
    battery_control_pv_first_night_verified: bool = False
    battery_export_enabled: bool = False

    battery_control_remote_ems_switch_entity: str = (
        "switch.sigen_plant_remote_ems_controlled_by_home_assistant"
    )
    battery_control_mode_select_entity: str = "select.sigen_plant_remote_ems_control_mode"
    battery_control_charge_limit_entity: str = "number.sigen_plant_ess_max_charging_limit"
    battery_control_discharge_limit_entity: str = "number.sigen_plant_ess_max_discharging_limit"
    battery_control_charge_cutoff_entity: str = (
        "number.sigen_plant_ess_charge_cut_off_state_of_charge"
    )
    battery_control_discharge_cutoff_entity: str = (
        "number.sigen_plant_ess_discharge_cut_off_state_of_charge"
    )
    battery_control_watchdog_health_entity: str = ""
    battery_control_watchdog_ack_entity: str = ""
    # Optional on systems without a Gateway. When set, the planner reserve also
    # owns grid-connected Backup SoC; native/off-grid discharge stays at 0%.
    battery_control_backup_soc_entity: str = ""

    # Deliberate export asks the ESS to back the exported energy.
    battery_control_export_command_mode: str = SIGENERGY_MODE_COMMAND_DISCHARGING_ESS_FIRST
    # ESS First curtails PV to zero whenever PV is producing, at any discharge limit
    # (measured 2026-08-19 at both 0.5 kW and 4.0 kW). Exporting under it in daylight
    # therefore throws away generation to sell stored energy. PV First keeps PV on and
    # exports PV plus battery, so export switches modes on measured PV.
    battery_control_export_pv_command_mode: str = SIGENERGY_MODE_COMMAND_DISCHARGING_PV_FIRST
    battery_control_export_pv_threshold_kw: float = Field(default=0.2, ge=0)

    # Explicit local-restore values; never populate from HA number-entity fallback states.
    # Unset until inventory supplies them. Required when mode=control or battery_control_enabled.
    battery_control_local_charge_limit_kw: float | None = Field(default=None, gt=0)
    battery_control_local_discharge_limit_kw: float | None = Field(default=None, gt=0)
    battery_control_local_charge_cutoff_pct: float | None = Field(default=None, ge=0, le=100)

    battery_control_max_soc_pct: float = Field(default=100.0, ge=0, le=100)
    battery_control_charge_cutoff_margin_pct: float = Field(default=0.5, ge=0, le=100)
    battery_control_discharge_cutoff_margin_pct: float = Field(default=0.5, ge=0, le=100)

    battery_control_cadence_seconds: float = Field(default=30.0, ge=0)
    battery_control_max_plan_age_seconds: float = Field(default=900.0, ge=0)
    battery_control_max_telemetry_age_seconds: float = Field(default=120.0, ge=0)
    # SoC emits only on a 0.1% change, so it is bounded by age rather than required to
    # update within a command's verification window.
    battery_control_max_soc_age_seconds: float = Field(default=300.0, ge=0)
    # A pinned SoC stops emitting entirely, so age alone cannot distinguish "full and
    # steady" from "feed dead". Verification already proves the integration is live via
    # post-command battery power, so an over-age SoC is accepted when it sits this far
    # from the cut-off it guards — far enough that drift cannot have crossed it.
    battery_control_stale_soc_headroom_pct: float = Field(default=10.0, ge=0, le=100)
    battery_control_command_poll_seconds: float = Field(default=1.0, ge=0)
    battery_control_command_timeout_seconds: float = Field(default=30.0, ge=0)
    # Contract: physical Standby/command verification deadline is at least 15 seconds.
    battery_control_physical_verify_timeout_seconds: float = Field(default=30.0, ge=0)
    battery_control_heartbeat_interval_seconds: float = Field(default=15.0, ge=0)
    battery_control_heartbeat_expiry_seconds: float = Field(default=60.0, ge=0)
    battery_control_lease_ttl_seconds: float = Field(default=300.0, gt=0)
    battery_control_lease_renew_interval_seconds: float = Field(default=30.0, gt=0)
    battery_control_standby_neutral_band_kw: float = Field(default=0.12, ge=0)
    battery_control_deadband_kw: float = Field(default=0.12, ge=0)
    battery_control_min_actionable_meter_effect_kw: float = Field(default=0.50, gt=0)
    battery_control_retry_limit: int = Field(default=2, ge=0)
    battery_control_lockout_duration_seconds: float = Field(default=3600.0, ge=0)
    battery_control_activation_margin_pln_kwh: float = Field(default=0.05, ge=0)
    battery_control_fixed_activation_cost_pln: float = Field(default=0.10, ge=0)

    # --- PV forecast ---
    pv_lat: float = 51.9194
    pv_lon: float = 19.1451
    pv_planes: list[PvPlane] = Field(
        default_factory=lambda: [PvPlane(peak_kwp=7.0, tilt=35, azimuth=0)]
    )
    pv_forecast_provider: Literal["forecast_solar", "none"] = "forecast_solar"

    # --- Derived ---
    @property
    def battery_control_min_command_kw(self) -> float:
        """Admit executable commands 20 W above the monitoring floor."""
        return math.ceil((self.battery_control_deadband_kw + 0.02) * 1000) / 1000

    @property
    def eta_charge(self) -> float:
        """One-way charge efficiency: sqrt(round-trip)."""
        return math.sqrt(self.battery_round_trip_efficiency)

    @property
    def eta_discharge(self) -> float:
        """One-way discharge efficiency: sqrt(round-trip)."""
        return math.sqrt(self.battery_round_trip_efficiency)

    @property
    def soc_min_kwh(self) -> float:
        return self._configured_battery_capacity() * self.battery_soc_min_pct / 100.0

    @property
    def soc_max_kwh(self) -> float:
        return self._configured_battery_capacity() * self.battery_soc_max_pct / 100.0

    def _configured_battery_capacity(self) -> float:
        if self.battery_capacity_kwh is None:
            raise ValueError("battery capacity is unresolved until capability discovery")
        return self.battery_capacity_kwh

    @property
    def step_hours(self) -> float:
        return self.step_minutes / 60.0

    @property
    def battery_actuation_live(self) -> bool:
        """True when mode is control and battery_control_enabled is set."""
        return self.mode == "control" and self.battery_control_enabled

    def local_restore_values(self) -> tuple[float, float, float, float]:
        """Configured restore limits/charge cutoff and fixed native discharge cutoff."""
        charge_kw = self.battery_control_local_charge_limit_kw
        discharge_kw = self.battery_control_local_discharge_limit_kw
        charge_cutoff = self.battery_control_local_charge_cutoff_pct
        if (
            charge_kw is None
            or discharge_kw is None
            or charge_cutoff is None
        ):
            raise ValueError("local restore values are required for battery control")
        return charge_kw, discharge_kw, charge_cutoff, SIGENERGY_NATIVE_DISCHARGE_CUTOFF_PCT

    @field_validator("battery_round_trip_efficiency")
    @classmethod
    def _validate_efficiency(cls, v: float) -> float:
        if not 0 < v <= 1:
            raise ValueError("battery_round_trip_efficiency must be in (0, 1]")
        return v

    @model_validator(mode="after")
    def _validate_battery_soc_thresholds(self) -> Self:
        if not (0.0 <= self.battery_soc_min_pct <= self.battery_soc_max_pct <= 100.0):
            raise ValueError(
                "battery SoC thresholds must be ordered: 0 <= reserve <= maximum <= 100"
            )
        return self

    @model_validator(mode="after")
    def _validate_battery_control_settings(self) -> Self:
        self._validate_battery_control_mode_strings()
        self._validate_battery_control_limits_and_timings()
        if self.battery_control_backup_soc_entity:
            if not self.battery_control_backup_soc_entity.startswith("number."):
                raise ValueError("battery_control_backup_soc_entity must be a number entity")
            if not math.isclose(self.battery_soc_min_pct * 10,
                                round(self.battery_soc_min_pct * 10), abs_tol=1e-8):
                raise ValueError("managed Backup SoC requires a reserve in 0.1% increments")
        if self.mode == "control" or self.battery_control_enabled:
            self._validate_battery_control_entities()
        if self.mode == "control" and not self.battery_control_enabled:
            raise ValueError("mode=control requires battery_control_enabled")
        return self

    def _validate_battery_control_mode_strings(self) -> None:
        export_fields = {
            "battery_control_export_command_mode": self.battery_control_export_command_mode,
            "battery_control_export_pv_command_mode": (
                self.battery_control_export_pv_command_mode
            ),
        }
        for name, value in export_fields.items():
            if value not in SIGENERGY_KNOWN_MODES:
                raise ValueError(f"{name} is not a known Sigenergy mode option: {value!r}")
            if value == SIGENERGY_MODE_UNKNOWN:
                raise ValueError(f"{name} must not use Unknown mode option")
            if value not in SIGENERGY_SELECTABLE_MODES:
                raise ValueError(f"{name} mode option is not selectable by PvOpti: {value!r}")
            if value == SIGENERGY_MODE_STANDBY:
                raise ValueError(f"{name} must be distinct from Standby")
            if value not in SIGENERGY_DISCHARGE_MODES:
                raise ValueError(f"{name} must be a Sigenergy discharging mode: {value!r}")

    def _validate_battery_control_entities(self) -> None:
        required = {
            "battery_control_remote_ems_switch_entity": (
                self.battery_control_remote_ems_switch_entity
            ),
            "battery_control_mode_select_entity": self.battery_control_mode_select_entity,
            "battery_control_charge_limit_entity": self.battery_control_charge_limit_entity,
            "battery_control_discharge_limit_entity": self.battery_control_discharge_limit_entity,
            "battery_control_charge_cutoff_entity": self.battery_control_charge_cutoff_entity,
            "battery_control_discharge_cutoff_entity": self.battery_control_discharge_cutoff_entity,
        }
        missing = [name for name, value in required.items() if not str(value).strip()]
        if missing:
            raise ValueError(f"battery control entity id(s) missing: {', '.join(missing)}")

    def _validate_battery_control_limits_and_timings(self) -> None:
        if self.battery_control_cadence_seconds <= 0:
            raise ValueError("battery_control_cadence_seconds must be positive")
        if self.battery_control_max_plan_age_seconds <= 0:
            raise ValueError("battery_control_max_plan_age_seconds must be positive")
        if self.battery_control_max_telemetry_age_seconds <= 0:
            raise ValueError("battery_control_max_telemetry_age_seconds must be positive")
        if self.battery_control_command_poll_seconds <= 0:
            raise ValueError("battery_control_command_poll_seconds must be positive")
        if self.battery_control_command_timeout_seconds <= 0:
            raise ValueError("battery_control_command_timeout_seconds must be positive")
        if self.battery_control_heartbeat_interval_seconds <= 0:
            raise ValueError("battery_control_heartbeat_interval_seconds must be positive")
        if self.battery_control_heartbeat_expiry_seconds <= 0:
            raise ValueError("battery_control_heartbeat_expiry_seconds must be positive")
        if (
            self.battery_control_lease_renew_interval_seconds * 3
            > self.battery_control_lease_ttl_seconds
        ):
            raise ValueError(
                "battery_control_lease_renew_interval_seconds must be at most one third "
                "of battery_control_lease_ttl_seconds"
            )
        if self.battery_control_lockout_duration_seconds <= 0:
            raise ValueError("battery_control_lockout_duration_seconds must be positive")
        if self.battery_control_standby_neutral_band_kw <= 0:
            raise ValueError("battery_control_standby_neutral_band_kw must be positive")
        if self.battery_control_deadband_kw <= 0:
            raise ValueError("battery_control_deadband_kw must be positive")
        if (
            self.battery_control_min_actionable_meter_effect_kw
            <= self.battery_control_deadband_kw
        ):
            raise ValueError(
                "battery_control_min_actionable_meter_effect_kw must exceed "
                "battery_control_deadband_kw"
            )
        if self.battery_control_physical_verify_timeout_seconds < 15.0:
            raise ValueError(
                "battery_control_physical_verify_timeout_seconds must be at least 15 "
                "(Sigenergy physical verification contract)"
            )
        if self.mode == "control" or self.battery_control_enabled:
            missing_site_limits = [
                name
                for name in ("site_import_limit_kw", "site_export_limit_kw", "inverter_limit_kw")
                if getattr(self, name) is None
            ]
            if missing_site_limits:
                raise ValueError(
                    "control requires explicit site/inverter limits: "
                    + ", ".join(missing_site_limits)
                )
            missing_restore = [
                name
                for name in (
                    "battery_control_local_charge_limit_kw",
                    "battery_control_local_discharge_limit_kw",
                    "battery_control_local_charge_cutoff_pct",
                )
                if getattr(self, name) is None
            ]
            if missing_restore:
                raise ValueError(
                    "control requires explicit local restore values: "
                    + ", ".join(missing_restore)
                )
            if not (0.0 <= self.battery_control_max_soc_pct <= self.battery_soc_max_pct):
                raise ValueError(
                    "battery control SoC must be ordered: 0 <= control maximum <= battery maximum"
                )

    @model_validator(mode="after")
    def _validate_ev_readiness(self) -> Settings:
        if (
            "ev_departure_hour" in self.model_fields_set
            and "ev_readiness_start_hour" not in self.model_fields_set
        ):
            self.ev_readiness_start_hour = self.ev_departure_hour
        if not 0 <= self.ev_readiness_start_hour < self.ev_readiness_end_hour <= 24:
            raise ValueError("EV readiness must be a same-day start/end window")
        if self.ev_full_value_pln_kwh > self.ev_optional_value_pln_kwh:
            raise ValueError("EV full-band value must not exceed optional-band value")
        if self.ev_capacity_kwh <= 0 or self.ev_charge_power_kw <= 0:
            raise ValueError("EV capacity and charging power must be positive")
        if not 0 < self.ev_charge_efficiency <= 1:
            raise ValueError("EV charging efficiency must be in (0, 1]")
        if not 0 <= self.ev_minimum_target_soc_pct <= 100:
            raise ValueError("EV minimum target must be in [0, 100]")
        return self

    @field_validator("pv_planes", mode="before")
    @classmethod
    def _parse_pv_planes(cls, v: object) -> object:
        # pydantic-settings will JSON-decode complex env values automatically, but be
        # defensive if a raw string sneaks through.
        if isinstance(v, str):
            import json

            return json.loads(v)
        return v

@lru_cache
def get_settings() -> Settings:
    """Cached settings instance for use as a FastAPI dependency and elsewhere."""
    return Settings()
