import type { PlanStep } from "./api";

export const modeLabel = (mode: string) => ({ LOCAL_MSC: "Self-consumption", LOCAL_PV_EXPORT: "PV surplus export", PV_EXPORT: "PV surplus export", GRID_CHARGE: "Grid charge", EXPORT: "Battery export" }[mode] ?? mode);
export const modeDescription = (mode: string) => ({
  LOCAL_MSC: "Solar powers the home first, then charges the battery. The battery supports the home when needed; remaining solar surplus goes to the grid.",
  PV_EXPORT: "Sell surplus solar instead of charging the battery. The battery can still support the home; it is not forced to export.",
  GRID_CHARGE: "Charge the battery with grid electricity for use or sale later.",
  EXPORT: "Discharge stored battery energy to supply the home and sell the surplus, while preserving the battery reserve.",
}[mode === "LOCAL_PV_EXPORT" ? "PV_EXPORT" : mode] ?? "");
export const endTime = (step: PlanStep) => Date.parse(step.interval_start) + step.dt_hours * 3600000;

export function planSessions(steps: PlanStep[], now: number) {
  const sessions: { mode: string; start: number; end: number; soc: number }[] = [];
  for (const step of steps) {
    const start = Date.parse(step.interval_start);
    const end = endTime(step);
    if (end <= now) continue;
    const previous = sessions.at(-1);
    if (previous && previous.mode === step.mode && Math.abs(previous.end - start) < 1000) {
      previous.end = end;
      previous.soc = step.soc_pct_end;
    } else sessions.push({ mode: step.mode, start, end, soc: step.soc_pct_end });
  }
  return sessions;
}

export function socPoints(steps: PlanStep[]): [number, number][] {
  return steps.map((step) => [endTime(step), step.soc_pct_end]);
}

const activityBucketMs = 5 * 60_000;
const activityBucketStart = (time: number) => Math.floor(time / activityBucketMs) * activityBucketMs;

// Use the same clock-aligned timestamps for independently sampled site and EV data.
export function activityPoints<T extends { at: string; stale: boolean }>(
  samples: T[], read: (sample: T) => number | null, start: number, end: number,
): [number, number | null][] {
  const buckets = new Map<number, { sum: number; count: number }>();
  for (const sample of samples) {
    const at = Date.parse(sample.at);
    if (sample.stale || !(at >= start && at <= end)) continue;
    const value = read(sample);
    if (value == null || !Number.isFinite(value)) continue;
    const time = activityBucketStart(at);
    const bucket = buckets.get(time) ?? { sum: 0, count: 0 };
    bucket.sum += value;
    bucket.count += 1;
    buckets.set(time, bucket);
  }

  const points: [number, number | null][] = [];
  for (let time = activityBucketStart(start); time <= end; time += activityBucketMs) {
    const bucket = buckets.get(time);
    points.push([Math.max(time, start), bucket ? bucket.sum / bucket.count : null]);
  }
  return points;
}

// Hold each value for its full interval, but never connect across missing data.
export function intervalPoints(intervals: { start: number; end: number; value: number | null }[]): [number, number | null][] {
  return intervals.flatMap((interval, index) => {
    const points: [number, number | null][] = [[interval.start, interval.value]];
    if (interval.value !== null && intervals[index + 1]?.value === null) {
      points.push([interval.end - 1, interval.value]);
    }
    if (intervals[index + 1]?.start !== interval.end) {
      points.push([interval.end, interval.value], [interval.end, null]);
    }
    return points;
  });
}
