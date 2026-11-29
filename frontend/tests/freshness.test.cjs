const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { transformSync } = require("esbuild");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function load(file, mocks = {}, globals = {}) {
  const source = fs.readFileSync(path.join(__dirname, "../src", file), "utf8");
  const code = transformSync(source, {
    loader: file.endsWith(".tsx") ? "tsx" : "ts",
    target: "es2022", format: "cjs", jsx: "automatic",
  }).code;
  const exports = {};
  const module = { exports };
  const requireModule = name => mocks[name] ? { __esModule: true, ...mocks[name] } : require(name);
  vm.runInNewContext(code, { exports, module, require: requireModule, AbortController, Error, ...globals });
  return module.exports;
}

function snapshotHarness(fetcher) {
  const values = [], effects = [], timers = new Map(), listeners = new Map();
  let index = 0, mounted = false, now = 0, nextId = 0;
  const events = {
    visibilityState: "visible",
    addEventListener(name, fn) { listeners.set(name, fn); },
    removeEventListener(name) { listeners.delete(name); },
  };
  const hooks = load("hooks.ts", {
    react: {
      useState(initial) {
        const i = index++;
        if (!mounted) values[i] = typeof initial === "function" ? initial() : initial;
        return [values[i], value => { values[i] = value; }];
      },
      useRef(initial) {
        const i = index++;
        if (!mounted) values[i] = { current: initial };
        return values[i];
      },
      useEffect(fn) { if (!mounted) effects.push(fn); },
    },
  }, {
    Date: { now: () => now }, document: events, window: events,
    setTimeout: (fn, delay) => { timers.set(++nextId, { fn, at: now + delay }); return nextId; },
    clearTimeout: id => timers.delete(id),
  });
  function render() { index = 0; return hooks.useSnapshot(fetcher); }
  render(); mounted = true;
  const cleanups = effects.map(fn => fn());
  return {
    render, timers, listeners,
    event(name, visible = true) { events.visibilityState = visible ? "visible" : "hidden"; listeners.get(name)?.(); },
    unmount() { cleanups.forEach(fn => fn?.()); },
    async advance(ms) {
      for (let i = 0; i < 10; i++) await Promise.resolve();
      const target = now + ms;
      while (true) {
        const due = [...timers.entries()].filter(([, t]) => t.at <= target).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        const [id, timer] = due; now = timer.at; timers.delete(id); timer.fn();
        for (let i = 0; i < 10; i++) await Promise.resolve();
      }
      now = target;
      for (let i = 0; i < 10; i++) await Promise.resolve();
    },
  };
}

test("snapshot does not poll; return after five minutes refreshes once", async () => {
  let calls = 0;
  const h = snapshotHarness(async () => ++calls);
  await h.advance(299999);
  h.event("focus");
  assert.equal(calls, 1);
  await h.advance(1);
  h.event("visibilitychange", false);
  assert.equal(calls, 1);
  h.event("visibilitychange"); h.event("focus");
  await h.advance(0);
  assert.equal(calls, 2);
  assert.equal(h.render().data, 2);
  await h.advance(3600000);
  assert.equal(calls, 2);
  h.unmount();
  assert.equal(h.timers.size, 0);
  assert.equal(h.listeners.size, 0);
});

test("refresh failure retains captured data and timestamp; next return recovers", async () => {
  let calls = 0;
  const h = snapshotHarness(async () => {
    if (++calls === 2) throw new Error("offline");
    return calls;
  });
  await h.advance(300000); h.event("focus"); await h.advance(0);
  assert.equal(h.render().data, 1);
  assert.equal(h.render().receivedAt, 0);
  assert.equal(h.render().error, "offline");
  await h.advance(300000); h.event("focus"); await h.advance(0);
  assert.equal(h.render().data, 3);
  assert.equal(h.render().error, null);
  h.unmount();
});

test("timeout aborts fetch; unmount ignores late responses", async () => {
  let signal, resolve;
  const h = snapshotHarness(s => { signal = s; return new Promise(r => { resolve = r; }); });
  await h.advance(10000);
  assert.equal(signal.aborted, true);
  h.unmount(); resolve("late"); await h.advance(0);
  assert.equal(h.render().data, null);
});

test("an aborted network request reports a timeout and stops loading", async () => {
  const h = snapshotHarness(signal => new Promise((resolve, reject) => {
    signal.addEventListener("abort", () => reject(new Error("aborted")));
  }));
  await h.advance(10000);
  assert.equal(h.render().error, "Request timed out");
  assert.equal(h.render().loading, false);
  h.unmount();
});

test("API forwards cancellation to all dashboard requests", async () => {
  const controller = new AbortController(), seen = [];
  const { api } = load("api.ts", {}, { fetch: async (url, options) => {
    seen.push(options.signal); return { ok: true, json: async () => ({}) };
  } });
  await api.status(controller.signal); await api.plan(controller.signal);
  await api.prices(24, 72, controller.signal); await api.activity(controller.signal);
  assert.equal(seen.length, 4);
  assert.ok(seen.every(signal => signal === controller.signal));
});

const planHelpers = load("plan.ts");
test("power and price curves hold through contiguous intervals without filling gaps", () => {
  const points = planHelpers.intervalPoints([
    { start: 0, end: 100, value: -1 }, { start: 100, end: 200, value: 2 },
    { start: 300, end: 400, value: 3 },
  ]);
  assert.deepEqual(JSON.parse(JSON.stringify(points)), [[0,-1],[100,2],[200,2],[200,null],[300,3],[400,3],[400,null]]);
  const boundary = planHelpers.intervalPoints([{ start: 0, end: 100, value: 1 }, { start: 100, end: 200, value: null }]);
  assert.equal(boundary[1][0], 99);
  assert.equal(boundary[1][1], 1);
});
test("mode sessions merge contiguous slots but preserve gaps and exclude the past", () => {
  const now = Date.parse("2026-09-12T12:00:00Z");
  const steps = [
    ["11:45", "EXPORT"], ["12:00", "GRID_CHARGE"], ["12:15", "GRID_CHARGE"],
    ["13:00", "GRID_CHARGE"], ["13:15", "LOCAL_MSC"],
  ].map(([hour, mode], i) => ({ interval_start: `2026-09-12T${hour}:00Z`, dt_hours: .25, mode, soc_pct_end: 50 + i }));
  const sessions = planHelpers.planSessions(steps, now);
  assert.equal(sessions.length, 3);
  assert.equal(sessions[0].end, now + 1800000);
  assert.equal(sessions[0].soc, 52);
  assert.equal(sessions[1].start, now + 3600000);
  const soc = planHelpers.socPoints(steps);
  assert.equal(soc[1][0], now + 900000);
  assert.equal(soc[1][1], 51);
});

function renderDashboard(overrides = {}, hookError = null, planData = null) {
  const data = {
    now: "2026-09-12T12:00:00Z", mode: "control", control_enabled: true,
    telemetry: { ts: "2026-09-12T12:00:00Z", age_seconds: 0, max_age_seconds: 120, stale: false, ems_mode: "LOCAL_MSC", soc_pct: 68, pv_kw: 3, load_kw: 1, grid_import_kw: 0, grid_export_kw: 0, batt_charge_kw: 2, batt_discharge_kw: 0 },
    ev: null, ev_control: null, last_run: null,
    battery_control: { effective_state: "LOCAL_MSC", lockout: {}, watchdog_healthy: true, watchdog_stale: false, watchdog_age_seconds: 0, heartbeat_expiry_seconds: 120 },
    capabilities: { control_blockers: [] }, ...overrides,
  };
  const api = { status() {}, plan() {}, prices() {} };
  const { default: NowView } = load("views/NowView.tsx", {
    "../api": { api }, "../plan": planHelpers, "./PlanCharts": { default: () => null },
    "../hooks": { useSnapshot: fetcher => fetcher === api.status ? { data, error: hookError, loading: false } : { data: fetcher === api.plan ? planData : null, error: null, loading: false } },
  });
  return renderToStaticMarkup(React.createElement(NowView));
}

test("healthy snapshot has no persistent alarm fields or duplicate operating-mode rows", () => {
  const html = renderDashboard({
    last_run: {
      status: "ok", ts: "2026-09-12T12:00:00Z",
      safety: { control_authorized: false, control_blockers: ["lease_not_held", "watchdog_unhealthy"], warnings: [], blockers: [] },
    },
  });
  assert.doesNotMatch(html, /Needs attention|Telemetry stale|Lockout|Default operating mode|Pstryk billing meter|Relay confirmation|Opportunistic policy/);
  assert.match(html, /Optimizer active/);
  assert.match(html, /68/);
});

test("refresh failures keep snapshot and source-stale warnings visible", () => {
  const html = renderDashboard({ telemetry: { ts: "2026-09-12T11:00:00Z", stale: true, age_seconds: 3600, max_age_seconds: 120 } }, "offline");
  assert.match(html, /Refresh failed: offline/);
  assert.match(html, /Telemetry stale at capture/);
  assert.match(html, /Snapshot/);
  assert.match(html, /No reading/);
});

test("Power now shows the actual controller mode rather than native EMS or the plan", () => {
  for (const [state, label] of [
    ["LOCAL_MSC", "Self-consumption"],
    ["LOCAL_PV_EXPORT", "PV surplus export"],
    ["REMOTE_GRID_CHARGE", "Grid charge"],
    ["REMOTE_EXPORT", "Battery export"],
    ["ENTERING_REMOTE", "Entering remote"],
    ["RESTORING_LOCAL", "Restoring local"],
    ["RECOVERY_REQUIRED", "Recovery required"],
    ["LOCKOUT", "Lockout"],
  ]) {
    const html = renderDashboard({ battery_control: {
      effective_state: state, lockout: {}, watchdog_healthy: true,
      watchdog_age_seconds: 0, heartbeat_expiry_seconds: 120,
      active_action: { kind: "EXPORT", status: "STARTING" },
    } });
    assert.ok(html.includes(`title="Operating mode at snapshot; not the planned mode">Active now: ${label}</span>`), state);
    assert.match(html, /<dt>Inverter EMS mode<\/dt><dd>Self-consumption<\/dd>/);
  }
});

test("Power now uses observed EMS mode in preview or without controller status", () => {
  for (const battery_control of [null, { effective_state: "DRY_RUN", lockout: {},
    active_action: { kind: "EXPORT", status: "SHADOW" } }]) {
    const html = renderDashboard({ mode: "dry_run", control_enabled: false, battery_control });
    assert.match(html, /title="Operating mode at snapshot; not the planned mode">Active now: Self-consumption<\/span>/);
    assert.match(html, /Plan preview/);
  }
});

test("Planned next excludes the current window and includes a return to self-consumption", () => {
  const run = { run_id: "mode-plan", status: "ok", ts: "2026-09-12T11:59:00Z" };
  const steps = [
    ["12:00", "EXPORT"], ["12:15", "LOCAL_MSC"], ["12:30", "GRID_CHARGE"],
  ].map(([hour, mode]) => ({ interval_start: `2026-09-12T${hour}:00Z`, dt_hours: .25, mode, soc_pct_end: 60 }));
  const html = renderDashboard({ last_run: run }, null, { run, steps });
  assert.match(html, /Active now: Self-consumption/);
  assert.match(html, /<h2>Planned next<\/h2>/);
  assert.match(html, /<h3>Self-consumption /);
  assert.doesNotMatch(html, /<h3>Battery export /);
  const noChange = renderDashboard({ last_run: run }, null, { run, steps: steps.slice(0, 1) });
  assert.match(noChange, /No further mode changes in this plan/);
  assert.doesNotMatch(noChange, /Self-consumption throughout/);
});

test("mode descriptions distinguish solar surplus from stored battery export", () => {
  assert.match(planHelpers.modeDescription("PV_EXPORT"), /not forced to export/);
  assert.match(planHelpers.modeDescription("EXPORT"), /stored battery energy/);
  assert.equal(planHelpers.modeDescription("LOCAL_PV_EXPORT"), planHelpers.modeDescription("PV_EXPORT"));
});

test("blocked plans and relay recovery surface warnings instead of an active optimizer badge", () => {
  const html = renderDashboard({
    last_run: { status: "blocked", ts: "2026-09-12T12:00:00Z", reason: "Forecast unavailable" },
    ev_control: { enabled: true, reason: "relay retry backoff after turn_on verification failure" },
  });
  assert.match(html, /Optimizer paused/);
  assert.match(html, /EV charging: relay retry backoff/);
  assert.doesNotMatch(html, /Optimizer active/);
});

test("recovered action errors remain historical and provider failures stay operation-specific", () => {
  const html = renderDashboard({
    battery_control: {
      effective_state: "LOCAL_MSC", lockout: {}, watchdog_healthy: true,
      watchdog_age_seconds: 0, heartbeat_expiry_seconds: 120,
      current_failure: null,
      last_action: { result: "completed", failure_reason: "neutral_timeout", failure_scope: "historical" },
      latest_verified_recovery: { verified_at: "2026-09-12T11:59:00Z" },
    },
    providers: {
      pstryk_prices: { refresh_state: "succeeded", recovered_at: "2026-09-12T11:59:00Z" },
      pstryk_meter: { refresh_state: "failed", last_error: "http_503" },
    },
  });
  assert.match(html, /Historical failure: Neutral timeout/);
  assert.match(html, /Last verified recovery/);
  assert.match(html, /Pstryk meter refresh failed/);
  assert.doesNotMatch(html, /Current battery failure|Pstryk prices refresh failed/);
  assert.match(html, /Optimizer active/);
});

test("shortened first plan interval ends at its actual boundary", () => {
  const step = { interval_start: "2026-10-02T07:22:56Z", dt_hours: 424 / 3600,
    mode: "GRID_CHARGE", soc_pct_end: 50 };
  assert.equal(planHelpers.endTime(step), Date.parse("2026-10-02T07:30:00Z"));
});

test("activity averages offset site and EV samples on the same timeline without filling gaps", () => {
  const start = Date.parse("2026-09-12T12:01:00Z");
  const end = Date.parse("2026-09-12T12:12:00Z");
  const sample = (time, power, stale = false) => ({
    at: `2026-09-12T12:${time}Z`, power, stale,
  });
  const points = samples => planHelpers.activityPoints(samples, sample => sample.power, start, end);
  const site = points([
    sample("00:30", 20), sample("01:04", 2), sample("02:04", 4),
    sample("03:04", 20, true), sample("07:00", null), sample("10:15", 0),
  ]);
  const ev = points([sample("01:20", 1), sample("02:20", 2), sample("11:40", 2)]);
  const middle = Date.parse("2026-09-12T12:05:00Z");
  const last = Date.parse("2026-09-12T12:10:00Z");
  assert.deepEqual(JSON.parse(JSON.stringify(site)), [[start, 3], [middle, null], [last, 0]]);
  assert.deepEqual(JSON.parse(JSON.stringify(ev)), [[start, 1.5], [middle, null], [last, 2]]);
});

test("disabled EV control hides vehicle UI and warnings even with retained telemetry and plan", () => {
  const run = { run_id: "ev-plan", status: "ok", ts: "2026-09-12T12:00:00Z",
    safety: { warnings: ["EV readiness shortfall: 2 slots", "Load forecast low confidence"], blockers: [] } };
  const plan = { run, steps: [{ interval_start: run.ts, dt_hours: .25,
    mode: "LOCAL_MSC", soc_pct_end: 68, ev_planned_on: true }] };
  const overrides = {
    last_run: run,
    ev: { stale: true, age_seconds: 3600, max_age_seconds: 120, fault: true, soc_pct: 20 },
    ev_control: { enabled: false, reason: "unavailable", readiness_start_hour: 9,
      readiness_end_hour: 18, commitment: { shortfall_minutes: 30, soc_trajectory: [] } },
  };
  const disabled = renderDashboard(overrides, null, plan);
  assert.doesNotMatch(disabled, /EV charging|Vehicle telemetry|EV charger|EV readiness|Charging details/);
  assert.match(disabled, /Load forecast low confidence/);
  const enabled = renderDashboard({ ...overrides, ev_control: { ...overrides.ev_control, enabled: true } }, null, plan);
  assert.match(enabled, /EV charging scheduled now/);
  assert.match(enabled, /Vehicle telemetry stale|EV charger protection fault/);
  assert.match(enabled, /EV readiness shortfall/);
  assert.match(enabled, /Charging details/);
});

test("disabled EV control removes chart series, toggle and interval row", () => {
  const options = [];
  const { default: PlanCharts } = load("views/PlanCharts.tsx", {
    "../api": { api: {} }, "../hooks": { useDarkMode: () => false, useSnapshot: () => ({ data: null }) },
    "../plan": planHelpers, "./IssueTrack": { default: () => null },
    "echarts-for-react": { default: ({ option }) => { options.push(option); return null; } },
  });
  const props = { now: Date.parse("2026-09-12T12:00:00Z"), prices: null, currentPrice: null,
    planError: null, priceError: null, loading: false, revision: 0,
    plan: { run: null, steps: [{ interval_start: "2026-09-12T12:00:00Z", dt_hours: .25,
      mode: "LOCAL_MSC", soc_pct_end: 68, grid_import_kw: 0, grid_export_kw: 0,
      battery_charge_kw: 0, battery_discharge_kw: 0, ev_charge_kw: 1.8 }] } };
  for (const evEnabled of [false, true]) {
    const html = renderToStaticMarkup(React.createElement(PlanCharts, { ...props, evEnabled }));
    assert.equal(html.includes("EV charge"), evEnabled);
    assert.equal(options.at(-1).series.some(series => series.name === "EV charge"), evEnabled);
    assert.match(html, /Grid import|Battery charge/);
    assert.match(html, /class="key-pv-export">PV surplus export/);
    assert.match(html, /class="key-export">Battery export/);
    assert.match(html, /What the modes mean/);
    assert.match(html, /not forced to export/);
  }
});
