import { useEffect, useRef, useState } from "react";

export function usePolling<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  intervalMs = 15000,
  timeoutMs = 10000
): { data: T | null; error: string | null; loading: boolean; elapsedSeconds: number } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const [clock, setClock] = useState(Date.now);
  const latestFetcher = useRef(fetcher);
  useEffect(() => { latestFetcher.current = fetcher; }, [fetcher]);

  useEffect(() => {
    let active = true;
    let next: ReturnType<typeof setTimeout>;
    let timeout: ReturnType<typeof setTimeout>;
    let controller: AbortController;
    const run = async () => {
      const startedAt = Date.now();
      controller = new AbortController();
      timeout = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const result = await latestFetcher.current(controller.signal);
        if (active && !controller.signal.aborted) {
          setData(result);
          setError(null);
          // Include request latency rather than making delayed samples look younger.
          setReceivedAt(startedAt);
        }
      } catch (e) {
        if (active) setError(controller.signal.aborted ? "Request timed out" : e instanceof Error ? e.message : String(e));
      } finally {
        clearTimeout(timeout);
        if (active) {
          setLoading(false);
          next = setTimeout(run, intervalMs);
        }
      }
    };
    run();
    const id = setInterval(() => setClock(Date.now()), 1000);
    return () => {
      active = false;
      clearInterval(id);
      clearTimeout(next);
      clearTimeout(timeout);
      controller.abort();
    };
  }, [intervalMs, timeoutMs]);

  return { data, error, loading, elapsedSeconds: receivedAt === null ? 0 : Math.max(0, (clock - receivedAt) / 1000) };
}
