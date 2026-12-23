import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { ApiError } from "./api";

interface Polled<T> {
  key: string;
  data: T | null;
  error: ApiError | null;
}

/**
 * Loads something now and then again and again.
 *
 * `next` gets the newest data and says how many milliseconds to wait, or null to stop.
 * The next request starts only after the last one ended, so answers never overtake each other.
 */
export function usePolling<T>(
  key: string,
  load: (signal: AbortSignal) => Promise<T>,
  next: (data: T | null) => number | null,
) {
  const [state, setState] = useState<Polled<T>>({ key, data: null, error: null });
  const [round, setRound] = useState(0);
  const latest = useRef({ load, next });

  useEffect(() => {
    latest.current = { load, next };
  });

  useEffect(() => {
    const abort = new AbortController();
    let timer: number | undefined;

    async function run() {
      let data: T | null = null;
      try {
        data = await latest.current.load(abort.signal);
        if (abort.signal.aborted) return;
        setState({ key, data, error: null });
      } catch (problem) {
        if (abort.signal.aborted) return;
        const error = problem instanceof ApiError ? problem : new ApiError(0, String(problem));
        setState((old) => ({ key, data: old.key === key ? old.data : null, error }));
      }
      const wait = latest.current.next(data);
      if (wait !== null) timer = window.setTimeout(run, document.hidden ? Math.max(wait, 10_000) : wait);
    }

    void run();
    return () => {
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [key, round]);

  const refresh = useCallback(() => setRound((n) => n + 1), []);
  const current = state.key === key;
  return { data: current ? state.data : null, error: current ? state.error : null, refresh };
}

const onHashChange = (changed: () => void) => {
  window.addEventListener("hashchange", changed);
  return () => window.removeEventListener("hashchange", changed);
};

/** The workflow in the address, so that reload, back and links work. */
export function useSelected(): string | null {
  const hash = useSyncExternalStore(onHashChange, () => window.location.hash);
  return /^#\/w\/([\w-]+)$/.exec(hash)?.[1] ?? null;
}

export const select = (id: string | null) => {
  window.location.hash = id ? `#/w/${id}` : "#/";
};
