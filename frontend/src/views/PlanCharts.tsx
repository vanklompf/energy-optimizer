import { useState } from "react";
import ReactECharts from "echarts-for-react";
import type { EChartsOption } from "echarts";
import { api } from "../api";
import type { PlanResponse, PricesResponse, PriceNow } from "../api";
import { useDarkMode, useSnapshot } from "../hooks";
import { endTime, intervalPoints, modeDescription, modeLabel, planSessions, socPoints } from "../plan";
import IssueTrack from "./IssueTrack";

const labelTime = (value: number | string) => new Date(value).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const labelDate = (value: number | string) => new Date(value).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const decimal = (n: number | null | undefined, digits = 2) => n == null ? "—" : n.toFixed(digits);
const day = 24 * 3600000;
const fields = [
  { name: "Grid import", label: "Grid import", field: "grid_import_kw", sign: 1, color: "#245DC1", dark: "#82B5FF" },
  { name: "Grid export", label: "Grid export", field: "grid_export_kw", sign: -1, color: "#7757C5", dark: "#B49BEA" },
  { name: "Battery charge", label: "Battery in", field: "battery_charge_kw", sign: 1, color: "#087F78", dark: "#63CDBB" },
  { name: "Battery discharge", label: "Battery out", field: "battery_discharge_kw", sign: -1, color: "#A36220", dark: "#E6A16C" },
  { name: "EV charge", label: "EV charge", field: "ev_charge_kw", sign: 1, color: "#AD407E", dark: "#EA98C6" },
] as const;

function recordedPoints<T extends { at: string; stale: boolean }>(
  samples: T[], read: (sample: T) => number | null, maxGap = 360000,
) {
  const points: [number, number | null][] = [];
  for (const sample of samples) {
    const at = Date.parse(sample.at);
    const previous = points.at(-1);
    // Site history can include five-minute Home Assistant backfill samples.
    if (previous && at - previous[0] > maxGap) points.push([previous[0] + 1, null]);
    points.push([at, sample.stale ? null : read(sample)]);
  }
  return points;
}

export default function PlanCharts({ plan, prices, currentPrice, now, planError, priceError, loading, evEnabled, revision }: {
  plan: PlanResponse | null; prices: PricesResponse | null; currentPrice: PriceNow | null; now: number;
  planError: string | null; priceError: string | null; loading: boolean; evEnabled: boolean; revision: number;
}) {
  const dark = useDarkMode();
  const [range, setRange] = useState("24");
  const [selected, setSelected] = useState("");
  const [visible, setVisible] = useState<Record<string, boolean>>({});
  const past = range === "past";
  const history = useSnapshot(api.activity, revision, past);
  const activity = history.data;
  const steps = plan?.steps ?? [];
  const powerFields = fields.filter(series => evEnabled || series.field !== "ev_charge_kw");
  const palette = dark ? { text: "#DCE7EF", muted: "#A4B5C6", line: "#344759", blue: "#82B5FF", teal: "#63CDBB", soc: "#EAC568", surface: "#203140" } : { text: "#172B3A", muted: "#54697B", line: "#DFE7ED", blue: "#245DC1", teal: "#087F78", soc: "#91600B", surface: "#FFFFFF" };
  const lastEnd = steps.length ? endTime(steps[steps.length - 1]) : now + day;
  const min = past ? (activity ? Date.parse(activity.start) : now - day) : now;
  const max = past ? (activity ? Date.parse(activity.now) : now) : range === "full" ? Math.max(now + 3600000, lastEnd) : now + day;
  const common: EChartsOption = {
    animation: false,
    textStyle: { fontFamily: "Public Sans Variable, Roboto, sans-serif", color: palette.text },
    aria: { enabled: true },
    tooltip: { trigger: "axis", triggerOn: "click", confine: true, backgroundColor: palette.surface, borderColor: palette.line, textStyle: { color: palette.text, fontSize: 12 }, valueFormatter: value => typeof value === "number" ? value.toFixed(2) : String(value ?? "—") },
    grid: { left: 42, right: 38, top: 56, bottom: 34 },
    legend: { type: "scroll", top: 2, left: 4, right: 4, itemWidth: 14, itemHeight: 8, textStyle: { color: palette.text, fontSize: 12 }, pageTextStyle: { color: palette.text }, pageIconColor: palette.text },
    xAxis: { type: "time", min, max, splitNumber: 4, axisLabel: { color: palette.muted, fontSize: 11, hideOverlap: true, formatter: value => new Date(value).getHours() === 0 ? new Date(value).toLocaleDateString([], { month: "short", day: "numeric" }) : labelTime(value) }, axisLine: { lineStyle: { color: palette.line } }, axisTick: { show: false } },
    yAxis: { type: "value", name: "PLN/kWh", nameTextStyle: { color: palette.muted, align: "left" }, axisLabel: { color: palette.muted, fontSize: 11 }, splitLine: { lineStyle: { color: palette.line } } },
  };
  const marker = { silent: true, symbol: "none", data: [{ xAxis: now }], lineStyle: { color: palette.muted, type: "dashed" as const }, label: { show: false } };
  const points = prices?.prices ?? [];
  // Include each hourly interval's endpoint; do not draw across missing hours.
  const priceData = (field: "buy_gross" | "sell_gross", estimated: boolean) => intervalPoints(points.map(p => {
    const start = Date.parse(p.interval_start);
    const value = (p.source === "forecast") === estimated ? p[field] : null;
    return { start, end: start + 3600000, value };
  }));
  const priceOption: EChartsOption = { ...common, series: [
    ...([false, true] as const).flatMap(estimated => (["buy_gross", "sell_gross"] as const).map((field, index) => ({
      name: index === 0 ? "Buy" : "Sell",
      type: "line" as const, step: "end" as const, showSymbol: false, connectNulls: false,
      data: priceData(field, estimated), itemStyle: { color: index === 0 ? palette.blue : palette.teal },
      lineStyle: { width: 2.5, type: estimated ? "dashed" as const : "solid" as const },
      ...(!past && !estimated && index === 0 ? { markLine: marker } : {}),
    }))),
  ] };
  const historicalSeries = past ? [
    ...powerFields.map(({ name, label, color, dark: darkColor, field, sign }) => ({
      name, label, color: dark ? darkColor : color,
      data: field === "ev_charge_kw"
        ? recordedPoints(activity?.ev_samples ?? [], sample => sample.power_kw, 120000)
        : recordedPoints(activity?.samples ?? [], sample => {
          const value = sample[field];
          return value == null ? null : value * sign;
        }),
    })),
    { name: "Solar", label: "Solar", color: dark ? "#EAC568" : "#AD7000", data: recordedPoints(activity?.samples ?? [], sample => sample.pv_kw) },
    { name: "Home", label: "Home", color: palette.muted, data: recordedPoints(activity?.samples ?? [], sample => sample.load_kw) },
    { name: "Battery %", label: "Battery %", color: palette.soc, data: recordedPoints(activity?.samples ?? [], sample => sample.soc_pct) },
  ] : [];
  const hasMeasurements = historicalSeries.some(series => series.data.some(([, value]) => value != null));
  const seriesControls = past ? historicalSeries : [
    ...powerFields.map(series => ({ name: series.name, label: series.label, color: dark ? series.dark : series.color })),
    { name: "Battery %", label: "Battery %", color: palette.soc },
  ];
  const powerOption: EChartsOption = { ...common,
    legend: { show: false, selected: visible },
    grid: { left: 42, right: 38, top: 28, bottom: 34 },
    yAxis: [
      { type: "value", name: "kW", nameTextStyle: { color: palette.muted }, axisLabel: { color: palette.muted, fontSize: 11 }, splitLine: { lineStyle: { color: palette.line } } },
      { type: "value", name: "%", min: 0, max: 100, interval: 50, nameTextStyle: { color: palette.soc }, axisLabel: { color: palette.soc, fontSize: 11 }, splitLine: { show: false } },
    ],
    series: past ? historicalSeries.map(series => ({
      name: series.name, type: "line", yAxisIndex: series.name === "Battery %" ? 1 : 0,
      symbol: (_value, { dataIndex }) => (
        series.data[dataIndex - 1]?.[1] == null && series.data[dataIndex + 1]?.[1] == null ? "circle" : "none"
      ),
      symbolSize: 4, connectNulls: false, data: series.data,
      itemStyle: { color: series.color },
      lineStyle: { width: 1.5, type: series.name === "Battery %" ? "dashed" : "solid" },
    })) : [
      ...powerFields.map((series, index) => ({ name: series.name, type: "line" as const, step: "end" as const, showSymbol: false,
        data: intervalPoints(steps.map(step => ({ start: Date.parse(step.interval_start), end: endTime(step), value: step[series.field] * series.sign }))),
        itemStyle: { color: dark ? series.dark : series.color }, lineStyle: { width: 1.8 }, areaStyle: { opacity: 0.07 }, ...(index === 0 ? { markLine: marker } : {}),
      })),
      { name: "Battery %", type: "line", yAxisIndex: 1, showSymbol: false, data: socPoints(steps), itemStyle: { color: palette.soc }, lineStyle: { width: 2, type: "dashed" } },
    ],
  };
  const visibleSteps = steps.filter(step => endTime(step) > min && Date.parse(step.interval_start) < max);
  const selectedStep = visibleSteps.find(step => step.interval_start === selected) ?? visibleSteps[0];
  const sessions = planSessions(steps, min).filter(session => session.start < max);
  const pricesInRange = points.filter(point => {
    const start = Date.parse(point.interval_start);
    return start + 3600000 > min && start < max;
  });
  const estimated = pricesInRange.some(point => point.source === "forecast");
  const controls = <div className={past ? "series-controls history-controls" : "series-controls"} aria-label="Visible power series">
    {seriesControls.map(series => (
      <button key={series.name} aria-label={series.name} aria-pressed={visible[series.name] !== false} onClick={() => setVisible(current => ({ ...current, [series.name]: current[series.name] === false }))}>
        <span style={{ background: series.color }} />{series.label}
      </button>
    ))}
  </div>;
  return <section className="charts-panel" aria-label="Optimizer charts">
    <div className="chart-heading"><h2>{past ? "Prices & activity" : "Prices & power plan"}</h2><div className="range-control" aria-label="Chart time range">{[["24", "Next 24h"], ["full", "Full plan"], ["past", "Past 24h"]].map(([value, label]) => <button key={value} aria-pressed={range === value} onClick={() => setRange(value)}>{label}</button>)}</div></div>
    <p className="range-caption muted">{labelDate(min)} – {labelDate(max)}</p>
    <div className="price-heading"><h3>Electricity prices</h3><div className="price-plaque"><span>Buy <b>{decimal(currentPrice?.buy_gross, 3)}</b></span><span>Sell <b>{decimal(currentPrice?.sell_gross, 3)}</b></span><small>PLN/kWh now</small></div></div>
    {priceError && <p className="inline-warning" role="status">Prices could not refresh: {priceError}{prices ? ". Showing the previous snapshot." : ""}</p>}
    {pricesInRange.length > 0 ? <ReactECharts option={priceOption} style={{ height: 230 }} notMerge /> : <p className="empty-state">{loading ? "Loading prices…" : "No prices available in this window."}</p>}
    {estimated && <p className="muted chart-note">Dashed prices are estimates beyond published coverage.</p>}
    <div className="section-heading power-chart-heading"><h3>{past ? "Recorded power" : "Power plan"}</h3><span className="muted">{past ? "Measured readings" : plan?.run ? `Calculated ${labelTime(plan.run.ts)}` : ""}</span></div>
    {past ? <>
      {history.error && <p className="inline-warning" role="status">Activity could not refresh.{activity ? " Showing the previous snapshot." : " Use Refresh to try again."}</p>}
      {hasMeasurements && controls}
      {activity && <IssueTrack issues={activity.issues} start={min} end={max} />}
      {(hasMeasurements || !!activity?.issues.length) &&
        <ReactECharts key="activity" option={powerOption} style={{ height: 290 }} notMerge />
      }
      {hasMeasurements
        ? <p className="muted chart-note">Tap the chart to inspect a reading. Gaps show missing or stale data. Below zero: export or battery discharge.</p>
        : <p className="empty-state">{activity ? "No valid power readings in this window." : history.loading ? "Loading recorded activity…" : "Recorded activity is unavailable."}</p>}
    </> : <>
      {planError && <p className="inline-warning" role="status">Plan could not refresh: {planError}{plan ? ". Showing the previous snapshot." : ""}</p>}
      {plan?.run && plan.run.status !== "ok" && <p className="inline-warning">{plan.run.status.replace(/_/g, " ")} plan; scheduled actions may not be applied.</p>}
      {steps.length > 0 ? <>
        {controls}
        <ReactECharts key="plan" option={powerOption} style={{ height: 290 }} notMerge />
        <div className="mode-strip" aria-label="Planned inverter modes">{sessions.map(session => {
          const start = Math.max(session.start, min); const end = Math.min(session.end, max);
          return <span key={session.start} className={`mode-segment mode-${session.mode}`} style={{ left: `${100 * (start - min) / (max - min)}%`, width: `${100 * (end - start) / (max - min)}%` }} title={`${modeLabel(session.mode)}: ${labelDate(start)}–${labelDate(end)}`} />;
        })}</div>
        <div className="mode-key"><span className="key-self">Self-consumption</span><span className="key-pv-export">PV surplus export</span><span className="key-charge">Grid charge</span><span className="key-export">Battery export</span></div>
        <details className="interval-details"><summary>What the modes mean</summary><dl className="mode-guide">{["LOCAL_MSC", "PV_EXPORT", "GRID_CHARGE", "EXPORT"].map(mode => <div key={mode}><dt>{modeLabel(mode)}</dt><dd>{modeDescription(mode)}</dd></div>)}</dl></details>
        <p className="muted chart-note">Tap a chart to inspect. Below zero: export or battery discharge.</p>
        <details className="interval-details"><summary>Inspect a plan interval</summary>{selectedStep ? <><label htmlFor="plan-interval">Interval</label><select id="plan-interval" value={selectedStep.interval_start} onChange={event => setSelected(event.target.value)}>{visibleSteps.map(step => <option key={step.interval_start} value={step.interval_start}>{labelDate(step.interval_start)}–{labelTime(endTime(step))}</option>)}</select><p><strong>{modeLabel(selectedStep.mode)}</strong> · Battery ends at {decimal(selectedStep.soc_pct_end, 0)}%</p><p className="muted">{modeDescription(selectedStep.mode)}</p><dl>{powerFields.map(series => <div key={series.field}><dt>{series.name}</dt><dd>{decimal(selectedStep[series.field])} kW</dd></div>)}</dl></> : <p className="muted">No plan intervals in this range.</p>}</details>
      </> : <p className="empty-state">{loading ? "Loading plan…" : "No plan yet. Waiting for an optimizer run."}</p>}
    </>}
  </section>;
}
