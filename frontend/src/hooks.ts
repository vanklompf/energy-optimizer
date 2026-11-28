import { useEffect, useRef, useState } from "react";

// A snapshot is refreshed explicitly, or when returning to a tab after five minutes.
// Its measurements describe the captured instant, not a simulated live clock.
export function useSnapshot<T>(fetcher: (signal: AbortSignal) => Promise<T>, revision = 0, enabled = true) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const latestFetcher = useRef(fetcher);
  latestFetcher.current = fetcher;

  useEffect(() => {
    if (!enabled) return;
    let active = true;
    let busy = false;
    let attemptedAt = 0;
    let controller: AbortController | undefined;
    let timeout: ReturnType<typeof setTimeout> | undefined;
    const run = async () => {
      if (busy) return;
      busy = true;
      attemptedAt = Date.now();
      setLoading(true);
      const request = new AbortController();
      controller = request;
      timeout = setTimeout(() => request.abort(), 10000);
      try {
        const result = await latestFetcher.current(request.signal);
        if (active && !request.signal.aborted) {
          setData(result);
          setReceivedAt(Date.now());
          setError(null);
        }
      } catch (e) {
        if (active) setError(request.signal.aborted ? "Request timed out" : e instanceof Error ? e.message : String(e));
      } finally {
        clearTimeout(timeout);
        busy = false;
        if (active) setLoading(false);
      }
    };
    const onReturn = () => {
      if (document.visibilityState === "visible" && Date.now() - attemptedAt >= 300000) void run();
    };
    void run();
    document.addEventListener("visibilitychange", onReturn);
    window.addEventListener("focus", onReturn);
    return () => {
      active = false;
      clearTimeout(timeout);
      controller?.abort();
      document.removeEventListener("visibilitychange", onReturn);
      window.removeEventListener("focus", onReturn);
    };
  }, [revision, enabled]);

  return { data, error, loading, receivedAt };
}

export function useDarkMode() {
  const [dark, setDark] = useState(() => window.matchMedia("(prefers-color-scheme: dark)").matches);
  useEffect(() => {
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const update = () => setDark(media.matches);
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return dark;
}
