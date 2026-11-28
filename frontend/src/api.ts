export interface Telemetry {
  ts: string;
  soc_pct: number | null;
  batt_charge_kw: number | null;
  batt_discharge_kw: number | null;
  pv_kw: number | null;
  load_kw: number | null;
  grid_import_kw: number | null;
  grid_export_kw: number | null;
  ems_mode: string | null;
  stale: boolean;
  age_seconds: number;
  max_age_seconds: number;
}

export interface PriceNow {
  interval_start: string;
  buy_gross: number | null;
  sell_gross: number | null;
  full_price: number | null;
  is_cheap: boolean | null;
  is_expensive: boolean | null;
  source: string;
}

export interface BillingMeter {
  source: "pstryk";
  interval_start: string;
  interval_end: string;
  import_kwh: number;
  export_kwh: number;
  balance_kwh: number | null;
  settled: boolean;
  fetched_at: string;
}

export interface RunSummary {
  run_id: string;
  ts: string;
  mode: string;
  status: string;
  reason: string | null;
  objective_pln: number | null;
  horizon_hours: number;
  known_price_hours: number;
  solve_ms: number | null;
  solver_name: string | null;
  termination_status: string | null;
  solution_status: string | null;
  solver_version: string | null;
  configured_time_limit_seconds: number | null;
  incumbent_objective_pln: number | null;
  best_bound_pln: number | null;
  gap: number | null;
  safety: RunSafety | null;
}

export interface LoadDeficientBucket {
  local_hour: number;
  weekend: boolean;
  distinct_dates: number;
  required_distinct_dates: number;
  affected_intervals: string[];
}

export interface LoadForecastDiagnostics {
  lookback_days: number;
  expected_completed_hours: number;
  complete_telemetry_hours: number;
  settled_meter_hours: number;
  matched_hours: number;
  rejected_hours: {
    incomplete_telemetry: number;
    missing_settlement: number;
    settlement_without_complete_telemetry: number;
  };
  status: string;
  forecast_points: number;
  low_confidence_points: number;
  deficient_buckets: LoadDeficientBucket[];
}

export interface RunSafety {
  status: string;
  blockers: string[];
  warnings: string[];
  control_enabled: boolean;
  control_authorized: boolean;
  control_blockers: string[];
  forecast_diagnostics?: { load?: LoadForecastDiagnostics };
  authorization_context?: "planning_only";
  live_authorization?: { state: "not_evaluated"; lease: "not_evaluated"; watchdog: "not_evaluated" };
}

export interface StatusResponse {
  mode: string;
  control_enabled: boolean;
  now: string;
  telemetry: Telemetry | null;
  current_price: PriceNow | null;
  billing_meter: BillingMeter | null;
  last_run: RunSummary | null;
  planning_in_progress: boolean;
  ev: EvTelemetry | null;
  ev_control: EvControl;
  battery_control: BatteryControlStatus;
  capabilities: CapabilityStatus;
  providers?: Record<string, ProviderStatus>;
}

export interface ProviderStatus {
  refresh_state: "unknown" | "failed" | "succeeded";
  last_attempt?: string;
  last_success?: string;
  last_error?: string | null;
  failure_started_at?: string;
  recovered_at?: string;
  planning_coverage?: {
    contiguous_hours: number;
    requested_hours: number;
    minimum_covered: boolean;
    complete: boolean;
  };
}

export interface CapabilityStatus {
  state: "ok" | "cached" | "fallback" | "drift" | "unresolved";
  configured: Record<string, number | null>;
  effective: {
    battery_capacity_kwh: number;
    battery_max_charge_kw: number;
    battery_max_discharge_kw: number;
    inverter_ac_limit_kw: number;
    site_import_limit_kw: number;
    site_export_limit_kw: number;
    grid_import_limit_kw: number;
    grid_export_limit_kw: number;
  } | null;
  discovery_error: string | null;
  discovery_observed_at?: string | null;
  last_discovery_error?: string | null;
  last_discovery_error_at?: string | null;
  evidence_source?: string;
  drift: boolean;
  errors: string[];
  control_blockers: string[];
}

export interface BatteryControlAction {
  command_id: string;
  created_at: string;
  updated_at: string;
  source_run_id: string | null;
  interval_start: string;
  authorization_allowed: boolean | null;
  intent: Record<string, unknown> | null;
  blockers: string[] | null;
  observed_state: string | null;
  result: string;
  error_code: string | null;
  latency_ms: number | null;
  physical_verification: Record<string, unknown> | null;
  failure_reason?: string | null;
  failure_scope?: "historical" | "current";
}

export interface ActiveBatteryAction {
  action_id: string;
  kind: "GRID_CHARGE" | "EXPORT" | "PV_EXPORT";
  status: string;
  source_run_id: string;
  interval_start: string;
  interval_end: string;
  requested_power_kw: number;
  target_energy_kwh: number;
  delivered_energy_kwh: number;
  cutoff_soc_pct: number;
  failure_reason: string | null;
  [field: string]: unknown;
}

export interface BatteryControlStatus {
  mode: string;
  battery_control_enabled: boolean;
  export_enabled: boolean;
  grid_charge_enabled: boolean;
  effective_state: string;
  controller_state: string;
  current_failure?: { reason: string; observed_at: string; action_id: string | null } | null;
  latest_verified_recovery?: { verified_at: string; action_id: string | null; scope: string } | null;
  lease: {
    held: boolean;
    owner_id: string | null;
    expires_at: string | null;
    self_owner_id: string | null;
  };
  watchdog_healthy: boolean;
  watchdog_reason: string;
  watchdog_observed_at: string | null;
  watchdog_age_seconds: number | null;
  watchdog_stale: boolean;
  mqtt_configured: boolean;
  mqtt_connected: boolean;
  mqtt_heartbeat_published: boolean;
  heartbeat_age_seconds: number | null;
  heartbeat_expiry_seconds: number;
  current_intent: Record<string, unknown> | null;
  steady_state: "LOCAL_MSC";
  active_action: ActiveBatteryAction | null;
  last_action: BatteryControlAction | null;
  last_verified_action: BatteryControlAction | null;
  last_fallback_at: string | null;
  last_fallback_verified: boolean;
  lockout: {
    active: boolean;
    until: string | null;
    reason: string | null;
  };
  physical_verification: Record<string, unknown> | null;
}

export interface EvTelemetry {
  ts: string;
  age_seconds: number;
  max_age_seconds: number;
  soc_pct: number | null;
  charging_status: string | null;
  charging_active: boolean | null;
  plugged_in: boolean;
  switch_on: boolean | null;
  power_kw: number | null;
  fault: boolean;
  stale: boolean;
}

export interface EvControl {
  enabled: boolean;
  target_soc_pct: number;
  minimum_target_soc_pct: number;
  morning_target_soc_pct: number;
  readiness_target_soc_pct: number;
  departure_hour: number;
  readiness_start_hour: number;
  readiness_end_hour: number;
  timezone: string;
  optional_value_pln_kwh: number;
  full_value_pln_kwh: number;
  commitment: {
    status: string;
    ready_now: boolean;
    ready_at: string | null;
    current_deficit_stored_kwh: number | null;
    shortfall_minutes: number;
    soc_trajectory: { interval_end: string; soc_pct: number }[];
    expected_connection_at?: string | null;
    availability_assumption?: string;
    available?: boolean;
  } | null;
  relay_settle_seconds: number;
  relay_verify_interval_seconds: number;
  relay_verify_timeout_seconds: number;
  relay_failure_backoff_minutes: number;
  opportunistic_grid_allowed: boolean;
  forecast_surplus_factor: number;
  battery_reserve_pct: number;
  battery_full_target_pct: number;
  policy_explanation: string;
  ts: string | null;
  desired_on: boolean;
  planned_on: boolean | null;
  action: string;
  reason: string;
}

export interface PricePoint {
  interval_start: string;
  buy_gross: number | null;
  sell_gross: number | null;
  full_price: number | null;
  is_cheap: boolean | null;
  is_expensive: boolean | null;
  source: string;
}

export interface PricesResponse {
  now: string;
  current_hour: string | null;
  prices: PricePoint[];
}

export interface PlanStep {
  interval_start: string;
  dt_hours: number;
  mode: "LOCAL_MSC" | "GRID_CHARGE" | "EXPORT" | "PV_EXPORT";
  commanded_battery_kwh: number;
  battery_charge_kwh: number;
  battery_discharge_kwh: number;
  grid_import_kwh: number;
  grid_export_kwh: number;
  soc_kwh_end: number;
  soc_pct_end: number;
  expected_cost_pln: number;
  reason_codes: string[];
  ev_charge_kwh: number;
  ev_planned_on: boolean;
  grid_import_kw: number;
  grid_export_kw: number;
  battery_charge_kw: number;
  battery_discharge_kw: number;
  ev_charge_kw: number;
}

export interface PlanResponse {
  run: RunSummary | null;
  steps: PlanStep[];
}

export interface ActivityIssue {
  at: string;
  title: string;
  detail: string | null;
}

interface RecordedSample {
  at: string;
  stale: boolean;
}

export interface ActivityResponse {
  start: string;
  now: string;
  samples: (RecordedSample & Pick<Telemetry, "grid_import_kw" | "grid_export_kw" | "pv_kw" | "load_kw" | "soc_pct"> & {
    battery_charge_kw: number | null;
    battery_discharge_kw: number | null;
  })[];
  ev_samples: (RecordedSample & { power_kw: number | null })[];
  issues: ActivityIssue[];
}

export interface AuthUser {
  sub: string;
  email?: string | null;
  name?: string | null;
  preferred_username?: string | null;
}

export interface AuthMeResponse {
  authenticated: boolean;
  oidc_enabled: boolean;
  user: AuthUser | null;
}

function redirectToLogin(): never {
  const next = `${window.location.pathname}${window.location.search}`;
  window.location.href = `/auth/login?next=${encodeURIComponent(next)}`;
  throw new Error("Authentication required");
}

async function getJSON<T>(url: string, signal?: AbortSignal): Promise<T> {
  const resp = await fetch(url, { signal });
  if (resp.status === 401) redirectToLogin();
  if (!resp.ok) throw new Error(`${url} -> ${resp.status}`);
  return resp.json() as Promise<T>;
}

export const api = {
  authMe: () => getJSON<AuthMeResponse>("/api/auth/me"),
  status: (signal?: AbortSignal) => getJSON<StatusResponse>("/api/status", signal),
  plan: (signal?: AbortSignal) => getJSON<PlanResponse>("/api/plan", signal),
  activity: (signal?: AbortSignal) => getJSON<ActivityResponse>("/api/activity", signal),
  prices: (pastHours = 12, futureHours = 24, signal?: AbortSignal) =>
    getJSON<PricesResponse>(`/api/prices?past_hours=${pastHours}&future_hours=${futureHours}`, signal),
};
