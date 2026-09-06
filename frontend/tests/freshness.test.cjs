const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function load(file, mocks = {}, globals = {}) {
  const source = fs.readFileSync(path.join(__dirname, "../src", file), "utf8");
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  vm.runInNewContext(code, {
    exports, require: (name) => mocks[name] ?? require(name), AbortController,
    ...globals,
  });
  return exports;
}

// Exercise the actual hook with deterministic effects, state and timers, without
// adding a browser/test-renderer dependency to this small frontend.
function pollingHarness(fetcher, interval = 100, timeout = 1000) {
  const values = [];
  const effects = [];
  const timers = new Map();
  let index = 0;
  let mounted = false;
  let now = 0;
  let nextId = 0;
  const schedule = (fn, delay, repeat = false) => {
    timers.set(++nextId, { fn, at: now + delay, delay, repeat });
    return nextId;
  };
  const hooks = load("hooks.ts", {
    react: {
      useState(initial) {
        const i = index++;
        if (!mounted) values[i] = typeof initial === "function" ? initial() : initial;
        return [values[i], (value) => { values[i] = value; }];
      },
      useRef(initial) {
        const i = index++;
        if (!mounted) values[i] = { current: initial };
        return values[i];
      },
      useEffect(fn) { if (!mounted) effects.push(fn); },
    },
  }, {
    Date: { now: () => now },
    setTimeout: (fn, delay) => schedule(fn, delay),
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn, delay) => schedule(fn, delay, true),
    clearInterval: (id) => timers.delete(id),
  });
  function render() {
    index = 0;
    return hooks.usePolling(fetcher, interval, timeout);
  }
  render();
  mounted = true;
  const cleanups = effects.map((fn) => fn());
  return {
    render,
    timers,
    unmount() { cleanups.forEach((fn) => fn?.()); },
    async advance(ms) {
      // Drain promise continuations across the VM realm before advancing timers.
      for (let i = 0; i < 10; i++) await Promise.resolve();
      const target = now + ms;
      while (true) {
        const due = [...timers.entries()].filter(([, t]) => t.at <= target)
          .sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        const [id, timer] = due;
        now = timer.at;
        if (timer.repeat) timer.at += timer.delay;
        else timers.delete(id);
        timer.fn();
        for (let i = 0; i < 10; i++) await Promise.resolve();
      }
      now = target;
      for (let i = 0; i < 10; i++) await Promise.resolve();
    },
  };
}

test("slow polling is serial; cleanup aborts work and ignores late responses", async () => {
  const requests = [];
  const h = pollingHarness((signal) => new Promise((resolve) => requests.push({ signal, resolve })));
  await h.advance(500);
  assert.equal(requests.length, 1);
  requests[0].resolve("first");
  await h.advance(0);
  assert.equal(h.render().data, "first");
  await h.advance(99);
  assert.equal(requests.length, 1);
  await h.advance(1);
  assert.equal(requests.length, 2);
  h.unmount();
  assert.equal(requests[1].signal.aborted, true);
  requests[1].resolve("late");
  await h.advance(5000);
  assert.equal(h.render().data, "first");
  assert.equal(requests.length, 2);
  assert.equal(h.timers.size, 0);
});

test("timeout aborts fetch and retries only after settlement; old data ages on failure", async () => {
  let calls = 0;
  let signal;
  const h = pollingHarness((s) => {
    calls++;
    if (calls === 1) return Promise.resolve("cached");
    signal = s;
    return new Promise((resolve, reject) => {
      s.addEventListener("abort", () => reject(new Error("aborted")));
    });
  });
  await h.advance(0);
  await h.advance(100);
  await h.advance(1000);
  assert.equal(signal.aborted, true);
  assert.equal(calls, 2);
  assert.equal(h.render().error, "Request timed out");
  assert.equal(h.render().data, "cached");
  assert.equal(h.render().elapsedSeconds, 1);
  await h.advance(100);
  assert.equal(calls, 3);
  h.unmount();
});

test("API forwards cancellation to fetch", async () => {
  const controller = new AbortController();
  const seen = [];
  const { api } = load("api.ts", {}, {
    fetch: async (url, options) => {
      seen.push([url, options.signal]);
      return { ok: true, json: async () => ({}) };
    },
  });
  await api.status(controller.signal);
  await api.plan(controller.signal);
  await api.prices(12, 24, controller.signal);
  assert.equal(seen.length, 3);
  assert.ok(seen.every(([, signal]) => signal === controller.signal));
});

test("NowView keeps stale samples and age visible during refresh failures", () => {
  const sample = { ts: "2026-09-05T12:00:00Z", age_seconds: 0, max_age_seconds: 120, stale: false };
  const data = {
    telemetry: sample, ev: { ...sample, max_age_seconds: 600 },
    ev_control: { minimum_target_soc_pct: 50, target_soc_pct: 100, departure_hour: 7,
      battery_reserve_pct: 20, battery_full_target_pct: 100 },
    battery_control: {
      effective_state: "DRY_RUN", lease: {}, lockout: {}, watchdog_healthy: true,
      watchdog_stale: false, watchdog_age_seconds: 0, heartbeat_expiry_seconds: 120,
      watchdog_reason: "ok",
    },
    capabilities: { control_blockers: [] },
  };
  const api = { status() {}, plan() {}, prices() {} };
  const { default: NowView } = load("views/NowView.tsx", {
    "../api": { api },
    "../hooks": { usePolling: (fetcher) => fetcher === api.status
      ? { data, error: "offline", loading: false, elapsedSeconds: 601 }
      : { data: null, error: null } },
    "echarts-for-react": () => null,
  });
  const html = renderToStaticMarkup(React.createElement(NowView));
  assert.match(html, /Refresh failed: offline/);
  assert.match(html, /Telemetry stale/);
  assert.match(html, /Vehicle telemetry stale/);
  assert.match(html, /Sample age: 601s/);
  assert.match(html, /unknown \/ stale/);
  assert.doesNotMatch(html, /watchdog healthy/);
});
