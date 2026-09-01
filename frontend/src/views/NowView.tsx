import ReactECharts from "echarts-for-react";
import { api, PlanStep } from "../api";
import { usePolling } from "../hooks";

const TEXT_COLOR = "#dcdfe4";
const AXIS_COLOR = "#8a909c";
const INACTIVE_COLOR = "#6b7280";
const SPLIT_COLOR = "#ffffff10";

function priceChartOption(prices: { interval_start: string; buy_gross: number | null; sell_gross: number | null }[], nowIso: string) {
  const buy = prices.map((p) => [p.interval_start, p.buy_gross] as [string, number | null]);
  const sell = prices.map((p) => [p.interval_start, p.sell_gross] as [string, number | null]);
  return {
    tooltip: { trigger: "axis" },
    legend: { data: ["Buy", "Sell"], textStyle: { color: TEXT_COLOR }, inactiveColor: INACTIVE_COLOR, top: 0 },
    grid: { left: 52, right: 16, top: 34, bottom: 28 },
    xAxis: {
      type: "time",
      axisLabel: { color: AXIS_COLOR },
      axisLine: { lineStyle: { color: "#ffffff22" } },
    },
    yAxis: {
      type: "value",
      name: "PLN/kWh",
      nameTextStyle: { color: AXIS_COLOR },
      axisLabel: { color: AXIS_COLOR },
      splitLine: { lineStyle: { color: SPLIT_COLOR } },
    },
    series: [
      {
        name: "Buy",
        type: "line",
        step: "end",
        showSymbol: false,
        data: buy,
        itemStyle: { color: "#61afef" },
        markLine: {
          symbol: "none",
          data: [{ xAxis: nowIso }],
          lineStyle: { color: "#e5c07b", type: "dashed" },
          label: { formatter: "now", color: "#e5c07b" },
        },
      },
      {
        name: "Sell",
        type: "line",
        step: "end",
        showSymbol: false,
        data: sell,
        itemStyle: { color: "#98c379" },
      },
    ],
  };
}

function PriceChart() {
  const { data, error } = usePolling(() => api.prices(12, 24), 60000);
  return (
    <div className="grid-single" style={{ marginBottom: 16 }}>
      <section className="panel">
        <h2>Prices — past &amp; forecast</h2>
        {error && <div className="badge badge-block">{error}</div>}
        {data && data.prices.length > 0 ? (
          <ReactECharts option={priceChartOption(data.prices, data.now)} style={{ height: 260 }} notMerge />
        ) : (
          <p className="muted">No price history yet.</p>
        )}
      </section>
    </div>
  );
}

type ChartTooltipPoint = {
  axisValueLabel: string;
  seriesName: string;
  value: number | [string, number];
};

type PowerField = keyof Pick<
  PlanStep,
  "grid_import_kw" | "grid_export_kw" | "battery_charge_kw" | "battery_discharge_kw" | "ev_charge_kw"
>;
type EnergyField = keyof Pick<
  PlanStep,
  "grid_import_kwh" | "grid_export_kwh" | "battery_charge_kwh" | "battery_discharge_kwh" | "ev_charge_kwh"
>;

const POWER_SERIES: {
  name: string;
  field: PowerField;
  energy: EnergyField;
  sign: 1 | -1;
  color: string;
  rateLabel: string;
}[] = [
  { name: "Grid import", field: "grid_import_kw", energy: "grid_import_kwh", sign: 1, color: "#e06c75", rateLabel: "Importing at" },
  { name: "Grid export", field: "grid_export_kw", energy: "grid_export_kwh", sign: -1, color: "#98c379", rateLabel: "Exporting at" },
  { name: "Battery charge", field: "battery_charge_kw", energy: "battery_charge_kwh", sign: 1, color: "#61afef", rateLabel: "Charging at" },
  { name: "Battery discharge", field: "battery_discharge_kw", energy: "battery_discharge_kwh", sign: -1, color: "#c678dd", rateLabel: "Discharging at" },
  { name: "EV charge", field: "ev_charge_kw", energy: "ev_charge_kwh", sign: 1, color: "#56b6c2", rateLabel: "EV charging at" },
];

function intervalEndIso(step: PlanStep): string {
  return new Date(Date.parse(step.interval_start) + step.dt_hours * 3_600_000).toISOString();
}

function powerStepData(steps: PlanStep[], field: PowerField, sign: 1 | -1): [string, number][] {
  if (steps.length === 0) return [];
  const data = steps.map((step) => [step.interval_start, sign * step[field]] as [string, number]);
  const last = steps[steps.length - 1];
  data.push([intervalEndIso(last), sign * last[field]]);
  return data;
}

function findPlanStep(steps: PlanStep[], timestamp: string | undefined): PlanStep | undefined {
  if (!timestamp || steps.length === 0) return undefined;
  const t = Date.parse(timestamp);
  if (Number.isNaN(t)) return undefined;
  for (const step of steps) {
    const start = Date.parse(step.interval_start);
    const end = start + step.dt_hours * 3_600_000;
    if (t >= start && t < end) return step;
  }
  const last = steps[steps.length - 1];
  const lastEnd = Date.parse(last.interval_start) + last.dt_hours * 3_600_000;
  if (Math.abs(t - lastEnd) < 1000) return last;
  return undefined;
}

function planChartOption(steps: PlanStep[], nowIso: string) {
  const soc = steps.map((s) => +s.soc_pct_end.toFixed(1));
  const socData = steps.map((s, index) => [s.interval_start, soc[index]] as [string, number]);
  if (steps.length > 0) {
    socData.push([intervalEndIso(steps[steps.length - 1]), soc[soc.length - 1]]);
  }

  return {
    tooltip: {
      trigger: "axis",
      formatter: (points: ChartTooltipPoint[]) => {
        const time = points[0]?.axisValueLabel ?? "";
        const timestamp = Array.isArray(points[0]?.value) ? points[0].value[0] : undefined;
        const step = findPlanStep(steps, timestamp);
        const values = points.flatMap((point) => {
          const value = Array.isArray(point.value) ? point.value[1] : point.value;
          if (value === 0) return [];
          if (point.seriesName === "SoC %") {
            return [`SoC ${Math.abs(value).toFixed(1)}%`];
          }
          const series = POWER_SERIES.find((item) => item.name === point.seriesName);
          if (!series) return [`${point.seriesName}: ${Math.abs(value).toFixed(2)} kW`];
          const energyText = step ? ` (${Number(step[series.energy]).toFixed(2)} kWh in slot)` : "";
          return [`${series.rateLabel} ${Math.abs(value).toFixed(2)} kW${energyText}`];
        });
        const mode = step ? `Mode: ${step.mode.replace("_", " ")}` : "";
        const cost = step ? `Expected cost: ${step.expected_cost_pln.toFixed(2)} PLN` : "";
        return [time, mode, cost, ...values].filter(Boolean).join("<br/>");
      },
    },
    legend: {
      data: ["SoC %", ...POWER_SERIES.map((series) => series.name)],
      textStyle: { color: TEXT_COLOR },
      inactiveColor: INACTIVE_COLOR,
    },
    grid: { left: 48, right: 48, top: 40, bottom: 60 },
    xAxis: {
      type: "time",
      axisLabel: {
        fontSize: 9,
        color: AXIS_COLOR,
        formatter: (value: string | number) => new Date(value).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }),
      },
      axisLine: { lineStyle: { color: "#ffffff22" } },
    },
    yAxis: [
      {
        type: "value",
        name: "kW",
        nameTextStyle: { color: AXIS_COLOR },
        axisLabel: { color: AXIS_COLOR },
        splitLine: { lineStyle: { color: SPLIT_COLOR } },
      },
      {
        type: "value",
        name: "SoC %",
        min: 0,
        max: 100,
        position: "right",
        nameTextStyle: { color: AXIS_COLOR },
        axisLabel: { color: AXIS_COLOR },
        splitLine: { show: false },
      },
    ],
    dataZoom: [{ type: "inside" }, { type: "slider", height: 16, bottom: 8 }],
    series: [
      ...POWER_SERIES.map((series, index) => ({
        name: series.name,
        type: "line",
        step: "end" as const,
        showSymbol: false,
        data: powerStepData(steps, series.field, series.sign),
        itemStyle: { color: series.color },
        lineStyle: { width: 1.5, color: series.color },
        areaStyle: { color: series.color, opacity: 0.28 },
        ...(index === 0
          ? {
              markLine: {
                symbol: "none",
                data: [{ xAxis: nowIso }],
                lineStyle: { color: "#e5c07b", type: "dashed" },
                label: { formatter: "now", color: "#e5c07b" },
              },
            }
          : {}),
      })),
      { name: "SoC %", type: "line", yAxisIndex: 1, data: socData, smooth: true, symbol: "none", lineStyle: { width: 2, color: "#e5c07b" } },
    ],
  };
}

function PlanChart() {
  const { data, error } = usePolling(api.plan, 30000);
  return (
    <div className="grid-single" style={{ marginBottom: 16 }}>
      <section className="panel">
        <h2>
          Power plan{" "}
          {data?.run && (
            <span className="muted">
              ({data.run.horizon_hours.toFixed(1)}h, {data.steps.length} steps, {Math.round((data.steps[0]?.dt_hours ?? 0) * 60)} min intervals, run {data.run.run_id.slice(0, 8)})
            </span>
          )}
        </h2>
        {error && <div className="badge badge-block">{error}</div>}
        {data && data.run && data.steps.length > 0 ? (
          <>
            <ReactECharts option={planChartOption(data.steps, new Date().toISOString())} style={{ height: 460 }} notMerge />
            <p className="muted">Planned power as a kW rate held across each interval, not kWh in the slot. Hover for mode and expected cost; measured live flows may differ after replanning.</p>
          </>
        ) : (
          <p className="muted">No plan yet. Waiting for an optimiser run.</p>
        )}
      </section>
    </div>
  );
}

function fmt(v: number | null | undefined, unit = "", digits = 2): string {
  if (v === null || v === undefined) return "—";
  return `${v.toFixed(digits)}${unit}`;
}

const STATUS_CLASS: Record<string, string> = {
  ok: "badge-ok",
  low_confidence: "badge-warn",
  blocked: "badge-block",
};

const CONTROL_BADGE: Record<string, { label: string; className: string }> = {
  DRY_RUN: { label: "DRY RUN", className: "badge-dryrun" },
  DISARMED: { label: "DISARMED", className: "badge-dryrun" },
  PREFLIGHT: { label: "PREFLIGHT", className: "badge-warn" },
  ARMED_IDLE: { label: "ARMED", className: "badge-ok" },
  ACTIVE_CHARGE: { label: "CHARGING", className: "badge-ok" },
  ACTIVE_DISCHARGE: { label: "DISCHARGING", className: "badge-ok" },
  LOCAL_MSC: { label: "LOCAL MSC", className: "badge-ok" },
  ENTERING_REMOTE: { label: "ENTERING REMOTE", className: "badge-warn" },
  REMOTE_GRID_CHARGE: { label: "GRID CHARGING", className: "badge-ok" },
  REMOTE_EXPORT: { label: "EXPORTING", className: "badge-ok" },
  RESTORING_LOCAL: { label: "RESTORING LOCAL", className: "badge-warn" },
  RECOVERY_REQUIRED: { label: "RECOVERY REQUIRED", className: "badge-block" },
  FALLBACK: { label: "FALLBACK", className: "badge-warn" },
  LOCKOUT: { label: "LOCKOUT", className: "badge-block" },
};

export default function NowView() {
  const { data, error, loading } = usePolling(api.status, 15000);

  if (loading && !data) return <div className="panel">Loading…</div>;
  if (error) return <div className="panel error">Error: {error}</div>;
  if (!data) return null;

  const t = data.telemetry;
  const price = data.current_price;
  const meter = data.billing_meter;
  const run = data.last_run;
  const loadDiagnostics = run?.safety?.forecast_diagnostics?.load;
  const ev = data.ev;
  const evControl = data.ev_control;
  const bc = data.battery_control;
  const capabilities = data.capabilities;
  const controlBadge = CONTROL_BADGE[bc.effective_state] ?? {
    label: bc.effective_state,
    className: "badge-warn",
  };
  const intent = bc.current_intent;
  const requestedPower =
    intent && typeof intent.requested_power_kw === "number"
      ? intent.requested_power_kw
      : null;
  const measuredCharge = t?.batt_charge_kw ?? null;
  const measuredDischarge = t?.batt_discharge_kw ?? null;
  const measuredPower =
    measuredCharge != null || measuredDischarge != null
      ? (measuredCharge ?? 0) - (measuredDischarge ?? 0)
      : null;

  return (
    <>
      <div className="panel" style={{ marginBottom: 16 }}>
        <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
          <div className={`badge ${controlBadge.className}`} style={{ fontSize: 14, padding: "6px 14px" }}>
            {controlBadge.label}
          </div>
          <span className="muted">
            mode={bc.mode} · enabled={String(bc.battery_control_enabled)} · watchdog=
            {bc.watchdog_healthy ? "healthy" : "unproven"}
          </span>
        </div>
        <ul className="metrics" style={{ marginTop: 12 }}>
          <li><span>Controller state</span><b>{bc.controller_state}</b></li>
          <li><span>Steady state</span><b>{bc.steady_state}</b></li>
          <li><span>Active action</span><b>{bc.active_action ? `${bc.active_action.kind} · ${bc.active_action.status}` : "none"}</b></li>
          <li><span>Lease</span><b>{bc.lease.held ? "held" : "free"}</b></li>
          <li><span>Requested power</span><b>{fmt(requestedPower, " kW")}</b></li>
          <li><span>Measured battery power</span><b>{fmt(measuredPower, " kW")}</b></li>
          <li><span>Last result</span><b>{bc.last_action?.result ?? "—"}</b></li>
          <li><span>Last latency</span><b>{fmt(bc.last_action?.latency_ms, " ms", 0)}</b></li>
          <li><span>Last fallback</span><b>{bc.last_fallback_at ? new Date(bc.last_fallback_at).toLocaleString() : "—"}</b></li>
          <li><span>Lockout</span><b>{bc.lockout.active ? bc.lockout.reason ?? "active" : "none"}</b></li>
        </ul>
        {bc.last_action?.blockers && bc.last_action.blockers.length > 0 && (
          <p className="reason">Blockers: {bc.last_action.blockers.join(", ")}</p>
        )}
        {bc.last_action?.error_code && (
          <p className="muted">Last error: {bc.last_action.error_code}</p>
        )}
        <p className={capabilities.control_blockers.length ? "reason" : "muted"}>
          Capabilities: {capabilities.state}
          {capabilities.effective
            ? ` · battery ${capabilities.effective.battery_max_charge_kw.toFixed(1)}/${capabilities.effective.battery_max_discharge_kw.toFixed(1)} kW · grid ${capabilities.effective.grid_import_limit_kw.toFixed(1)}/${capabilities.effective.grid_export_limit_kw.toFixed(1)} kW`
            : " · unresolved"}
          {capabilities.control_blockers.length
            ? ` · blockers: ${capabilities.control_blockers.join(", ")}`
            : ""}
        </p>
        <p className="muted">
          Physical verification is required for success; an HTTP 200 alone is never treated as actuated.
          Heartbeat age {bc.heartbeat_age_seconds == null ? "n/a" : `${Math.round(bc.heartbeat_age_seconds)}s`}
          {" "}/ expiry {bc.heartbeat_expiry_seconds}s.
        </p>
      </div>
      <PriceChart />
      <PlanChart />
      <div className="grid">
        <section className="panel">
          <h2>Live power</h2>
          {t?.stale && <div className="badge badge-warn" style={{ marginBottom: 10 }}>telemetry stale</div>}
          <ul className="metrics">
            <li><span>Battery SoC</span><b>{fmt(t?.soc_pct, " %", 1)}</b></li>
            <li><span>Battery charge</span><b>{fmt(t?.batt_charge_kw, " kW")}</b></li>
            <li><span>Battery discharge</span><b>{fmt(t?.batt_discharge_kw, " kW")}</b></li>
            <li><span>PV</span><b>{fmt(t?.pv_kw, " kW")}</b></li>
            <li><span>Load</span><b>{fmt(t?.load_kw, " kW")}</b></li>
            <li><span>Grid import (live inverter)</span><b>{fmt(t?.grid_import_kw, " kW")}</b></li>
            <li><span>Grid export (live inverter)</span><b>{fmt(t?.grid_export_kw, " kW")}</b></li>
            <li><span>EMS mode</span><b>{t?.ems_mode ?? "—"}</b></li>
          </ul>
        </section>

        <section className="panel">
          <h2>EV charging</h2>
          {ev?.fault && <div className="badge badge-block" style={{ marginBottom: 10 }}>Shelly protection fault</div>}
          {ev?.stale && <div className="badge badge-warn" style={{ marginBottom: 10 }}>vehicle telemetry stale</div>}
          <ul className="metrics">
            <li><span>Car SoC</span><b>{fmt(ev?.soc_pct, " %", 0)}</b></li>
            <li><span>Connected</span><b>{ev ? (ev.plugged_in ? "yes" : "no") : "—"}</b></li>
            <li><span>Charging</span><b>{ev?.charging_active ? "active" : "idle"}</b></li>
            <li><span>Garage relay</span><b>{ev?.switch_on == null ? "unknown" : ev.switch_on ? "on" : "off"}</b></li>
            <li><span>Charge power</span><b>{fmt(ev?.power_kw, " kW")}</b></li>
            <li><span>Control</span><b>{evControl.enabled ? "automatic" : "disabled"}</b></li>
            <li><span>Targets</span><b>{evControl.minimum_target_soc_pct.toFixed(0)}% by {String(evControl.departure_hour).padStart(2, "0")}:00 / {evControl.target_soc_pct.toFixed(0)}%</b></li>
          </ul>
          <p className="reason">{evControl.reason}</p>
          <p className="muted">
            <b>Relay confirmation:</b> after each command PvOpti waits {evControl.relay_settle_seconds}s,
            then checks every {evControl.relay_verify_interval_seconds}s for up to {evControl.relay_verify_timeout_seconds}s.
            This grace period is intentional because the garage Shelly has weak coverage. An unconfirmed activation
            is forced off and retried no sooner than {evControl.relay_failure_backoff_minutes} minutes later.
          </p>
          <p className="muted">
            <b>Opportunistic policy:</b> {evControl.policy_explanation} Only {Math.round(evControl.forecast_surplus_factor * 100)}%
            of predicted same-day surplus is counted; stationary-battery reserve is {evControl.battery_reserve_pct.toFixed(0)}% and its later-fill target is {evControl.battery_full_target_pct.toFixed(0)}%.
          </p>
        </section>

        <section className="panel">
          <h2>Pstryk billing meter</h2>
          <ul className="metrics">
            <li><span>Latest settled hour</span><b>{meter ? new Date(meter.interval_start).toLocaleString() : "—"}</b></li>
            <li><span>Imported</span><b>{fmt(meter?.import_kwh, " kWh", 3)}</b></li>
            <li><span>Exported</span><b>{fmt(meter?.export_kwh, " kWh", 3)}</b></li>
            <li><span>Net balance</span><b>{fmt(meter?.balance_kwh, " kWh", 3)}</b></li>
            <li><span>Source</span><b>{meter?.source ?? "waiting for settled data"}</b></li>
          </ul>
          <p className="muted">Settled hourly energy, not live power. Billing and load calibration use only Pstryk meter data; inverter grid readings are retained solely for live control.</p>
        </section>

        <section className="panel">
          <h2>Price now</h2>
          <ul className="metrics">
            <li><span>Buy</span><b>{fmt(price?.buy_gross, " PLN/kWh", 3)}</b></li>
            <li><span>Sell</span><b>{fmt(price?.sell_gross, " PLN/kWh", 3)}</b></li>
            <li>
              <span>Flag</span>
              <b>
                {price?.is_expensive ? "expensive" : price?.is_cheap ? "cheap" : "normal"}
              </b>
            </li>
            <li><span>Source</span><b>{price?.source ?? "—"}</b></li>
          </ul>
        </section>

        <section className="panel">
          <h2>Recommendation</h2>
          {run ? (
            <>
              <div className={`badge ${STATUS_CLASS[run.status] ?? ""}`}>{run.status}</div>
              <p className="reason">{run.reason ?? "No reason recorded"}</p>
              {run.safety?.warnings?.map((warning) => (
                <p className="reason" key={warning}>{warning}</p>
              ))}
              <ul className="metrics">
                <li><span>Expected value</span><b>{fmt(run.objective_pln ? -run.objective_pln : null, " PLN")}</b></li>
                <li><span>Known prices</span><b>{fmt(run.known_price_hours, " h", 0)}</b></li>
                {loadDiagnostics && (
                  <>
                    <li><span>Matched load hours</span><b>{loadDiagnostics.matched_hours} / {loadDiagnostics.expected_completed_hours}</b></li>
                    <li><span>Deficient load buckets</span><b>{loadDiagnostics.deficient_buckets.length}</b></li>
                  </>
                )}
              </ul>
              {loadDiagnostics && loadDiagnostics.deficient_buckets.length > 0 && (
                <p className="muted">
                  Load history gaps: {loadDiagnostics.deficient_buckets.map((bucket) =>
                    `${bucket.weekend ? "weekend" : "weekday"} ${String(bucket.local_hour).padStart(2, "0")}:00 (${bucket.distinct_dates}/${bucket.required_distinct_dates} dates)`
                  ).join(", ")}
                </p>
              )}
            </>
          ) : (
            <p>No optimiser run yet.</p>
          )}
        </section>
      </div>
    </>
  );
}
