import { useState } from "react";
import type { ReactNode } from "react";
import { api } from "../api";
import { useSnapshot } from "../hooks";
import { modeDescription, modeLabel, planSessions } from "../plan";
import PlanCharts from "./PlanCharts";

export function fmt(value: number | null | undefined, digits = 1) {
  return value == null ? "—" : value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
export const time = (value: string | number) => new Date(value).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
export const dateTime = (value: string | number) => new Date(value).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const readable = (value: string | null | undefined) => {
  if (!value) return "Unknown";
  if (/maximum.?self.?consumption|local_msc/i.test(value)) return "Self-consumption";
  return modeLabel(value).replace(/_/g, " ").toLowerCase().replace(/^./, c => c.toUpperCase());
};

export function Icon({ name }: { name: "solar" | "home" | "grid" | "battery" | "car" | "refresh" }) {
  const paths = {
    solar: <><circle cx="12" cy="12" r="4" /><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5" /></>,
    home: <><path d="m3 11 9-8 9 8M5 10v11h14V10M10 21v-7h4v7" /></>,
    grid: <><path d="m9 3-4 18m10-18 4 18M9 3h6M7 10h10M5 17h14M3 7h18M9 3l8 7-10 7m8-14-8 7 10 7" /></>,
    battery: <><rect x="3" y="6" width="17" height="12" rx="2" /><path d="M22 10v4M7 10v4m4-4v4m4-4v4" /></>,
    car: <><path d="m5 7 2-4h10l2 4 2 3v8H3v-8l2-3Zm0 0h14M3 18v3m18-3v3M6 13h2m8 0h2" /></>,
    refresh: <><path d="M20 7a9 9 0 1 0 1 8M20 2v6h-6" /></>,
  };
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name]}</svg>;
}

function PowerNode({ kind, label, value, detail, children }: { kind: "solar" | "home" | "grid" | "battery"; label: string; value: number | null | undefined; detail: string; children?: ReactNode }) {
  return (
    <div className={`power-node ${kind}`}>
      <div className="node-label"><Icon name={kind} />{label}</div>
      <div className="power-value">{fmt(value)} <small>kW</small></div>
      <span className="node-detail">{detail}</span>
      {children}
    </div>
  );
}

export default function NowView() {
  const [revision, setRevision] = useState(0);
  const status = useSnapshot(api.status, revision);
  const plan = useSnapshot(api.plan, revision);
  const prices = useSnapshot(signal => api.prices(24, 72, signal), revision);
  const { data } = status;
  const busy = status.loading || plan.loading || prices.loading;
  const t = data?.telemetry;
  const bc = data?.battery_control;
  const ev = data?.ev;
  const ec = data?.ev_control;
  const evEnabled = ec?.enabled === true;
  const run = data?.last_run;
  const now = data ? Date.parse(data.now) : Date.now();
  const steps = plan.data?.steps ?? [];
  const sessions = planSessions(steps, now);
  const next = sessions.find(session => session.start > now);
  const gridKnown = t?.grid_import_kw != null && t?.grid_export_kw != null;
  const batteryKnown = t?.batt_charge_kw != null && t?.batt_discharge_kw != null;
  const grid = gridKnown ? t.grid_import_kw! - t.grid_export_kw! : null;
  const battery = batteryKnown ? t.batt_charge_kw! - t.batt_discharge_kw! : null;
  const alerts: string[] = [];
  if (status.error) alerts.push(`Refresh failed: ${status.error}.${data ? " Showing the last snapshot." : " Use Refresh to try again."}`);
  if (data && !t) alerts.push("Power readings unavailable. Refresh after the next collection.");
  if (t && (t.stale || t.age_seconds > t.max_age_seconds)) alerts.push("Telemetry stale at capture. Power readings may be out of date.");
  if (evEnabled && ev && (ev.stale || ev.age_seconds > ev.max_age_seconds)) alerts.push("Vehicle telemetry stale at capture.");
  if (evEnabled && ev?.fault) alerts.push("EV charger protection fault.");
  if (ec?.enabled && /CRITICAL:|relay retry backoff|unavailable|not confirmed|not safe|no charging power/i.test(ec.reason)) alerts.push(`EV charging: ${ec.reason}`);
  if (bc?.lockout.active) alerts.push(`Battery control locked: ${readable(bc.lockout.reason)}.`);
  if (bc && ["RECOVERY_REQUIRED", "FALLBACK", "LOCKOUT"].includes(bc.effective_state)) alerts.push(`Battery control: ${readable(bc.effective_state)}.`);
  if (data?.control_enabled && bc && (!bc.watchdog_healthy || bc.watchdog_stale || bc.watchdog_age_seconds == null || bc.watchdog_age_seconds > bc.heartbeat_expiry_seconds)) alerts.push(`Watchdog unavailable: ${readable(bc.watchdog_reason)}.`);
  if (run && run.status !== "ok") alerts.push(`Plan ${readable(run.status).toLowerCase()}: ${run.reason ?? "See plan details."}`);
  alerts.push(...[...(run?.safety?.warnings ?? []), ...(run?.safety?.blockers ?? [])]
    .filter(alert => evEnabled || !/^EV\b/i.test(alert)));
  if (data?.control_enabled) alerts.push(...(data.capabilities.control_blockers ?? []));
  if (bc?.current_failure) alerts.push(`Current battery failure: ${readable(bc.current_failure.reason)}.`);
  for (const [operation, provider] of Object.entries(data?.providers ?? {})) {
    if (provider.refresh_state === "failed") alerts.push(
      `${readable(operation)} refresh failed${provider.last_attempt ? ` at ${dateTime(provider.last_attempt)}` : ""}: ${readable(provider.last_error)}.${provider.planning_coverage?.minimum_covered ? " Cached prices still cover the planning minimum." : ""}`
    );
  }
  if (evEnabled && ec?.commitment && ec.commitment.shortfall_minutes > 0) alerts.push(`EV readiness target has a planned shortfall of ${Math.round(ec.commitment.shortfall_minutes)} minutes.`);
  const planMatches = Boolean(plan.data?.run && run && plan.data.run.run_id === run.run_id);
  const optimizerPaused = data?.control_enabled && (
    (run != null && run.status !== "ok") || bc?.lockout.active ||
    ["RECOVERY_REQUIRED", "FALLBACK", "LOCKOUT"].includes(bc?.effective_state ?? "")
  );
  const nextEv = steps.find(step => step.ev_planned_on &&
    Date.parse(step.interval_start) + step.dt_hours * 3600000 > now);
  const optimizerLabel = optimizerPaused ? "Optimizer paused"
    : data?.control_enabled ? "Optimizer active"
    : data?.mode === "dry_run" ? "Plan preview" : "Automation off";
  const actualModeCode = bc && bc.effective_state !== "DRY_RUN"
    ? ({ LOCAL_PV_EXPORT: "PV_EXPORT", REMOTE_GRID_CHARGE: "GRID_CHARGE", REMOTE_EXPORT: "EXPORT" } as Record<string, string>)[bc.effective_state] ?? bc.effective_state
    : /maximum.?self.?consumption|local_msc/i.test(t?.ems_mode ?? "") ? "LOCAL_MSC" : t?.ems_mode;
  const actualMode = actualModeCode && modeDescription(actualModeCode) ? modeLabel(actualModeCode) : readable(actualModeCode);

  return (
    <>
      <div className="page-heading">
        <div>
          <h1>Your energy</h1>
          <p className="muted">
            {data ? `Snapshot ${dateTime(data.now)}` : status.loading ? "Loading snapshot…" : "Snapshot unavailable"}
          </p>
        </div>
        <button className="refresh-button" onClick={() => setRevision(v => v + 1)} disabled={busy}>
          <Icon name="refresh" />{busy ? "Refreshing" : "Refresh"}
        </button>
      </div>

      {alerts.length > 0 && (
        <section className="alerts" aria-label="System alerts" role="status">
          <strong>Needs attention</strong>
          <ul>{[...new Set(alerts)].map(alert => <li key={alert}>{alert}</li>)}</ul>
        </section>
      )}

      <div className="dashboard">
        <aside className="overview">
          <section className="power-panel" aria-labelledby="power-title">
            <div className="section-heading">
              <h2 id="power-title">Power now</h2>
              {t && <span className="muted">{time(t.ts)}</span>}
            </div>
            <div className="mode-badges">
              <span className="badge" title="Operating mode at snapshot; not the planned mode">Active now: {actualMode}</span>
              {data && (
                <span className={`badge ${optimizerPaused ? "badge-warn" : data.control_enabled ? "badge-ok" : "badge-neutral"}`}>
                  {optimizerLabel}
                </span>
              )}
            </div>
            {actualModeCode && modeDescription(actualModeCode) && <p className="active-mode muted">{modeDescription(actualModeCode)}</p>}
            <div className="power-grid">
              <PowerNode kind="solar" label="Solar" value={t?.pv_kw}
                detail={t?.pv_kw == null ? "No reading" : t.pv_kw > 0.01 ? "Generating" : "Idle"} />
              <PowerNode kind="home" label="Home" value={t?.load_kw} detail="Consumption" />
              <PowerNode kind="grid" label="Grid" value={grid == null ? null : Math.abs(grid)}
                detail={grid == null ? "No reading" : grid > 0.01 ? "↓ Importing" : grid < -0.01 ? "↑ Exporting" : "Idle"} />
              <PowerNode kind="battery" label="Battery" value={battery == null ? null : Math.abs(battery)}
                detail={battery == null ? "No reading" : battery > 0.01 ? "↓ Charging" : battery < -0.01 ? "↑ Discharging" : "Idle"}>
                <div className="battery-level">
                  {t?.soc_pct != null && <meter min={0} max={100} value={t.soc_pct} aria-label="Battery state of charge" />}
                  <b>{fmt(t?.soc_pct, 0)}%</b>
                </div>
              </PowerNode>
            </div>
          </section>

          {evEnabled && <section className="ev-panel" aria-labelledby="ev-title">
            <div className="section-heading">
              <h2 id="ev-title"><Icon name="car" /> EV charging</h2>
              <strong>{fmt(ev?.soc_pct, 0)}<small>%</small></strong>
            </div>
            <div className="ev-state">
              <span className="badge">
                {!ev ? "No reading" : ev.charging_active ? "Charging" : ev.plugged_in ? "Connected" : "Unplugged"}
              </span>
              {ev?.charging_active && <b>{fmt(ev.power_kw)} kW</b>}
            </div>
            {ec && (
              <>
                <p className="muted">
                  {ev?.soc_pct != null && !ev.stale && ev.age_seconds <= ev.max_age_seconds && ev.soc_pct >= ec.readiness_target_soc_pct
                    ? "Readiness target met"
                    : ec.commitment?.ready_at ? `${ec.commitment.expected_connection_at ? "Conditionally ready" : "Expected ready"} ${dateTime(ec.commitment.ready_at)}`
                    : `Readiness target ${fmt(ec.readiness_target_soc_pct, 0)}%`}
                </p>
                <details>
                  <summary>Charging details</summary>
                  <dl>
                    <div><dt>Morning target</dt><dd>{fmt(ec.morning_target_soc_pct, 0)}% by {String(ec.readiness_start_hour).padStart(2, "0")}:00</dd></div>
                    <div><dt>Daytime minimum</dt><dd>{fmt(ec.minimum_target_soc_pct, 0)}%</dd></div>
                    <div>
                      <dt>Readiness window</dt>
                      <dd>
                        {String(ec.readiness_start_hour).padStart(2, "0")}:00–{String(ec.readiness_end_hour).padStart(2, "0")}:00
                        <br />{ec.timezone}
                      </dd>
                    </div>
                    <div><dt>Planned end level</dt><dd>{fmt(ec.commitment?.soc_trajectory.at(-1)?.soc_pct, 0)}%</dd></div>
                    <div><dt>Charging control</dt><dd>{ec.enabled ? "Automatic" : "Disabled"}</dd></div>
                    {ec.commitment?.expected_connection_at && (
                      <div><dt>Assumed return</dt><dd>{dateTime(ec.commitment.expected_connection_at)}</dd></div>
                    )}
                  </dl>
                  <p className="muted">{ec.reason}</p>
                  {ec.commitment?.expected_connection_at && <p className="muted">Return estimate only; charging is excluded from the battery plan until connection is observed and automatic EV control is enabled.</p>}
                </details>
              </>
            )}
          </section>}
        </aside>

        <div className="planning">
          <PlanCharts plan={plan.data} prices={prices.data} currentPrice={data?.current_price ?? null}
            now={now} planError={plan.error} priceError={prices.error} loading={busy} evEnabled={evEnabled} revision={revision} />
          <section className="next-panel">
            <div className="section-heading">
              <h2>Planned next</h2>
              {data?.planning_in_progress && <span className="badge">Replanning</span>}
            </div>
            {planMatches && sessions.length > 0 ? next ? (
              <>
                <h3>{modeLabel(next.mode)} <span>{dateTime(next.start)}–{time(next.end)}</span></h3>
                <p className="muted">{modeDescription(next.mode)}</p>
                <p className="muted">Battery expected at {fmt(next.soc, 0)}% after this window.</p>
              </>
            ) : <p>No further mode changes in this plan.</p> : (
              <p className="muted">
                {!planMatches && plan.data?.run ? "Plan is updating. Refresh to see the latest decision."
                  : "No upcoming schedule. Refresh after the next optimizer run."}
              </p>
            )}
            {evEnabled && planMatches && nextEv && (
              <p className="ev-next">
                <Icon name="car" />
                {Date.parse(nextEv.interval_start) <= now ? "EV charging scheduled now"
                  : `EV charging from ${dateTime(nextEv.interval_start)}`}
              </p>
            )}
            {run && (
              <details>
                <summary>Plan details</summary>
                <dl>
                  <div><dt>Calculated</dt><dd>{dateTime(run.ts)}</dd></div>
                  <div><dt>Horizon</dt><dd>{fmt(run.horizon_hours, 0)} hours</dd></div>
                  <div><dt>Published price coverage</dt><dd>{fmt(run.known_price_hours, 0)} / {fmt(run.horizon_hours, 0)} hours</dd></div>
                  <div><dt>Optimization objective</dt><dd>{fmt(run.objective_pln, 2)} PLN</dd></div>
                  {run.safety?.authorization_context && <div><dt>Authorization snapshot</dt><dd>Planning only; live lease and watchdog not evaluated here.</dd></div>}
                </dl>
                <p className="muted">The objective includes model costs and stored-energy value; it is not a bill estimate.</p>
                {run.reason && <p className="muted">{run.reason}</p>}
              </details>
            )}
          </section>
        </div>
      </div>

      {bc && (
        <details className="system-details">
          <summary>System details</summary>
          <dl>
            <div><dt>Controller</dt><dd>{readable(bc.effective_state)}</dd></div>
            <div><dt>Inverter EMS mode</dt><dd>{readable(t?.ems_mode)}</dd></div>
            <div><dt>Battery automation</dt><dd>{bc.battery_control_enabled ? "Enabled" : "Disabled"}</dd></div>
            <div>
              <dt>Power sample</dt>
              <dd>{t ? `${dateTime(t.ts)} (${Math.floor(t.age_seconds)}s old at capture)` : "Unavailable"}</dd>
            </div>
            {bc.active_action && (
              <div><dt>Active action</dt><dd>{readable(bc.active_action.kind)} · {bc.active_action.kind === "PV_EXPORT"
                ? `charge ceiling ${fmt(bc.active_action.cutoff_soc_pct)}%; native power control`
                : `${fmt(bc.active_action.requested_power_kw)} kW`}</dd></div>
            )}
            {bc.last_action && (
              <div>
                <dt>Last action result</dt>
                <dd>{readable(bc.last_action.result)}{bc.last_action.failure_reason && ` · ${bc.last_action.failure_scope === "current" ? "Current failure" : "Historical failure"}: ${readable(bc.last_action.failure_reason)}`}</dd>
              </div>
            )}
            {bc.latest_verified_recovery && <div><dt>Last verified recovery</dt><dd>{dateTime(bc.latest_verified_recovery.verified_at)} (historical evidence)</dd></div>}
            {data?.capabilities.evidence_source && <div><dt>Capability evidence</dt><dd>{readable(data.capabilities.evidence_source)}</dd></div>}
            {data?.capabilities.last_discovery_error && <div><dt>Last discovery error</dt><dd>{data.capabilities.last_discovery_error_at ? dateTime(data.capabilities.last_discovery_error_at) : "Time unknown"} · {data.capabilities.last_discovery_error}</dd></div>}
            {Object.entries(data?.providers ?? {}).map(([operation, provider]) => (
              <div key={operation}><dt>{readable(operation)}</dt><dd>
                Refresh {provider.refresh_state}
                {provider.last_success && <> · last success {dateTime(provider.last_success)}</>}
                {provider.recovered_at && <> · recovered {dateTime(provider.recovered_at)}</>}
                {provider.planning_coverage && <> · cached coverage {provider.planning_coverage.contiguous_hours}/{provider.planning_coverage.requested_hours} hours</>}
              </dd></div>
            ))}
          </dl>
        </details>
      )}
    </>
  );
}
