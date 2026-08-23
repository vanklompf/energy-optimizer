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
  solver_input_sha256: string | null;
  solve_ms: number | null;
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
}

export interface StatusResponse {
  mode: string;
  control_enabled: boolean;
  now: string;
  telemetry: Telemetry | null;
  current_price: PriceNow | null;
  billing_meter: BillingMeter | null;
  last_run: RunSummary | null;
  ev: EvTelemetry | null;
  ev_control: EvControl;
  battery_control: BatteryControlStatus;
}

export interface BatteryControlAction {
  command_id: string;
  created_at: string;
  updated_at: string;
  source_run_id: string | null;
  interval_start: string | null;
  authorization_allowed: boolean;
  intent: Record<string, unknown> | null;
  blockers: string[] | null;
  requested_state: string | null;
  observed_state: string | null;
  result: string;
  error_code: string | null;
  latency_ms: number | null;
  physical_verification: Record<string, unknown> | null;
}

export interface ReentryBaseline {
  ready: boolean;
  reason_codes: string[];
  observed_seconds: number;
  sample_count: number;
  soc_pct: number | null;
  spans_kw: Record<string, number | null>;
  headroom_kw: Record<string, number>;
  suggested_direction: string | null;
  suggested_power_kw: number;
}

export interface SupervisedReentryStatus {
  kind: "supervised_reentry";
  request_id: string;
  phase: string;
  final_result: string | null;
  primary_failure_reason: string | null;
  baseline: ReentryBaseline;
  fallback?: Record<string, unknown>;
  completion_policy?: string[];
  expires_at?: string;
}

export interface BatteryControlStatus {
  mode: string;
  battery_control_enabled: boolean;
  export_enabled: boolean;
  grid_charge_enabled?: boolean;
  discharge_enabled?: boolean;
  gates_ok: boolean;
  effective_state: string;
  controller_state: string;
  lease: {
    held: boolean;
    owner_id: string | null;
    expires_at: string | null;
    self_owner_id: string | null;
  };
  watchdog_healthy: boolean;
  heartbeat_age_seconds: number | null;
  heartbeat_expiry_seconds: number;
  current_intent: Record<string, unknown> | null;
  supervised_reentry: SupervisedReentryStatus | null;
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
  departure_hour: number;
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
  pv_to_load_kwh: number;
  pv_to_battery_kwh: number;
  pv_to_grid_kwh: number;
  grid_to_load_kwh: number;
  grid_to_battery_kwh: number;
  battery_to_load_kwh: number;
  battery_to_grid_kwh: number;
  curtail_kwh: number;
  soc_pct_end: number;
  marginal_value: number | null;
  ev_charge_kwh: number;
  ev_planned_on: boolean;
}

export interface PlanResponse {
  run: RunSummary | null;
  steps: PlanStep[];
}

export interface PolicyResult {
  policy: string;
  net_cost_pln: number;
  import_kwh: number;
  export_kwh: number;
  battery_throughput_kwh: number;
}

export interface BacktestResponse {
  start: string;
  end: string;
  settled_start: string;
  settled_end: string;
  intervals: number;
  results: PolicyResult[];
}

export interface SavingsWindow {
  actual_cost_pln: number | null;
  optimiser_cost_pln: number | null;
  savings_pln: number | null;
  intervals: number;
  settled_start: string | null;
  settled_end: string | null;
  data_status: string;
}

export interface SavingsResponse {
  now: string;
  day: SavingsWindow;
  week: SavingsWindow;
}

export interface HourlyComparisonPoint {
  interval_start: string;
  buy_price: number;
  sell_price: number;
  actual_charge_kwh: number;
  actual_discharge_kwh: number;
  optimiser_charge_kwh: number | null;
  optimiser_discharge_kwh: number | null;
  actual_soc_pct: number | null;
  optimiser_soc_pct: number | null;
}

export interface HourlyComparisonResponse {
  now: string;
  tz: string;
  optimiser_status?: string;
  data_status: string;
  settled_start?: string;
  settled_end?: string;
  points: HourlyComparisonPoint[];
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

async function getJSON<T>(url: string): Promise<T> {
  const resp = await fetch(url);
  if (resp.status === 401) redirectToLogin();
  if (!resp.ok) throw new Error(`${url} -> ${resp.status}`);
  return resp.json() as Promise<T>;
}

async function postJSON<T>(url: string, body: unknown): Promise<T> {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (resp.status === 401) redirectToLogin();
  if (!resp.ok) {
    const error = (await resp.json().catch(() => ({}))) as { detail?: string };
    throw new Error(error.detail ?? `${url} -> ${resp.status}`);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  authMe: () => getJSON<AuthMeResponse>("/api/auth/me"),
  status: () => getJSON<StatusResponse>("/api/status"),
  plan: () => getJSON<PlanResponse>("/api/plan"),
  prices: (pastHours = 12, futureHours = 24) =>
    getJSON<PricesResponse>(`/api/prices?past_hours=${pastHours}&future_hours=${futureHours}`),
  savings: () => getJSON<SavingsResponse>("/api/savings"),
  hourlyComparison: (hours = 48) =>
    getJSON<HourlyComparisonResponse>(`/api/comparison/hourly?hours=${hours}`),
  dailyReports: () => getJSON<{ reports: Record<string, unknown>[] }>("/api/reports/daily"),
  clearLockout: () =>
    postJSON<{ cleared: boolean; state: string; lockout_active: boolean }>(
      "/api/control/lockout/clear",
      {},
    ),
  supervisedReentry: (body: {
    direction: "CHARGE" | "DISCHARGE" | "EXPORT";
    target_kw: number;
    duration_seconds: number;
    attended: true;
  }) =>
    postJSON<{
      armed: boolean;
      request_id: string;
      completion_policy: string[];
      phase: string;
      baseline: ReentryBaseline;
    }>("/api/control/reentry", body),
  backtest: async (body: {
    start: string;
    end: string;
    policies: string[];
  }): Promise<BacktestResponse> => {
    const resp = await fetch("/api/backtest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (resp.status === 401) redirectToLogin();
    if (!resp.ok) {
      const error = (await resp.json().catch(() => ({}))) as { detail?: string };
      throw new Error(error.detail ?? `backtest -> ${resp.status}`);
    }
    return resp.json() as Promise<BacktestResponse>;
  },
};
