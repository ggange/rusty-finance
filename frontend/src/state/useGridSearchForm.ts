import { useEffect, useState } from "react";
import { seedRanges } from "../lib/paramRanges";
import type { Dataset, FillTiming, ParamRange, StrategyMeta, StrategyType } from "../types/api";

/**
 * State shared by the forms that search a parameter grid (Sweep, Walk-forward):
 * which dataset and strategy, the metric to rank by, when orders fill, and the
 * grid itself, re-seeded from the strategy's defaults whenever it changes.
 */
export function useGridSearchForm(strategies: StrategyMeta[], datasets: Dataset[]) {
  const [dataset, setDataset] = useState(datasets[0]?.name ?? "");
  const [strategyType, setStrategyType] = useState<StrategyType>(strategies[0]?.type ?? "ma_ema");
  const [metric, setMetric] = useState("sharpe_ratio");
  const [fillTiming, setFillTiming] = useState<FillTiming>("next_open");
  const [paramRanges, setParamRanges] = useState<Record<string, ParamRange>>({});

  const selectedStrategy = strategies.find((s) => s.type === strategyType);

  // Re-seed the grid when the strategy changes.
  useEffect(() => {
    if (!selectedStrategy) return;
    setParamRanges(seedRanges(selectedStrategy.params));
  }, [strategyType]); // eslint-disable-line react-hooks/exhaustive-deps

  function setRange(name: string, field: keyof ParamRange, value: number) {
    setParamRanges((prev) => ({
      ...prev,
      [name]: { ...prev[name], [field]: value },
    }));
  }

  return {
    dataset, setDataset,
    strategyType, setStrategyType,
    metric, setMetric,
    fillTiming, setFillTiming,
    paramRanges, setRange,
    selectedStrategy,
  };
}

export type GridSearchForm = ReturnType<typeof useGridSearchForm>;
