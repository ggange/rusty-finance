import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api } from "../lib/apiClient";
import type { HealthResponse, StrategyMeta } from "../types/api";

interface UseStrategies {
  strategies: StrategyMeta[];
  health: HealthResponse | null;
  loading: boolean;
  error: string | null;
  /** Re-read the strategies folder, e.g. after adding or fixing a file. */
  reload: () => Promise<void>;
}

/**
 * The registry's reload, for any StrategyPicker below the provider. A context
 * rather than a prop, so the pickers nested in asset rows and plan editors get
 * it without every component in between passing it along.
 */
export const StrategyReloadContext = createContext<(() => void) | null>(null);

export function useStrategyReload(): (() => void) | null {
  return useContext(StrategyReloadContext);
}

/** Load the strategy registry and engine health once on mount. */
export function useStrategies(): UseStrategies {
  const [strategies, setStrategies] = useState<StrategyMeta[]>([]);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    Promise.all([api.strategies(), api.health()])
      .then(([s, h]) => {
        if (cancelled) return;
        setStrategies(s.strategies);
        setHealth(h);
      })
      .catch((e: Error) => {
        if (!cancelled) setError(e.message);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const reload = useCallback(async () => {
    try {
      const s = await api.strategies(true);
      setStrategies(s.strategies);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);

  return { strategies, health, loading, error, reload };
}
