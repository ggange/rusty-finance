import { useState } from "react";
import { ParamRangeGrid } from "../config/ParamRangeGrid";
import {
  EngineUnavailableNote,
  FillTimingField,
  GridSearchBaseFields,
} from "../config/GridSearchFields";
import { sweepableParams } from "../../lib/paramRanges";
import { useGridSearchForm } from "../../state/useGridSearchForm";
import { Button } from "../ui/Button";
import { Field } from "../ui/Field";
import { Input } from "../ui/Input";
import { Panel } from "../ui/Panel";
import type { Dataset, StrategyMeta, WalkForwardRequest } from "../../types/api";

interface WalkForwardFormProps {
  strategies: StrategyMeta[];
  datasets: Dataset[];
  initialCash: number;
  commission: number;
  slippagePct: number;
  onRun: (req: WalkForwardRequest) => void;
  running: boolean;
  engineAvailable: boolean;
}

export function WalkForwardForm({
  strategies,
  datasets,
  initialCash,
  commission,
  slippagePct,
  onRun,
  running,
  engineAvailable,
}: WalkForwardFormProps) {
  const form = useGridSearchForm(strategies, datasets);
  const [nWindows, setNWindows] = useState(5);
  const [trainFrac, setTrainFrac] = useState(0.7);

  function handleSubmit() {
    if (!form.dataset || !form.strategyType) return;
    onRun({
      dataset: form.dataset,
      strategy_type: form.strategyType,
      param_ranges: form.paramRanges,
      n_windows: nWindows,
      train_frac: trainFrac,
      metric: form.metric,
      initial_cash: initialCash,
      commission,
      slippage_pct: slippagePct,
      fill_timing: form.fillTiming,
    });
  }

  const canRun = !!form.dataset && !!form.strategyType && engineAvailable && !running;

  return (
    <div className="space-y-4">
      <Panel title="Walk-forward settings">
        <div className="space-y-3">
          <GridSearchBaseFields
            form={form}
            strategies={strategies}
            datasets={datasets}
            idPrefix="wf-"
            metricLabel="Optimise by"
          />

          <div className="grid grid-cols-2 gap-3">
            <Field label="Windows" htmlFor="wf-windows" hint="Number of rolling folds (≥ 2)">
              <Input
                id="wf-windows"
                type="number"
                min={2}
                max={20}
                step={1}
                value={nWindows}
                onChange={(e) => setNWindows(Number(e.target.value))}
              />
            </Field>
            <Field label="Train fraction" htmlFor="wf-trainfrac" hint="Fraction of each fold used for training (0–1)">
              <Input
                id="wf-trainfrac"
                type="number"
                min={0.1}
                max={0.95}
                step={0.05}
                value={trainFrac}
                onChange={(e) => setTrainFrac(Number(e.target.value))}
              />
            </Field>
          </div>

          <FillTimingField form={form} idPrefix="wf-" />
        </div>
      </Panel>

      {form.selectedStrategy && (
        <Panel title="Parameter ranges">
          <p className="mb-3 text-xs text-slate-500">
            Define ranges for the parameter grid. Best combo per fold is chosen by the selected metric.
          </p>
          <ParamRangeGrid
            params={sweepableParams(form.selectedStrategy.params)}
            ranges={form.paramRanges}
            onChange={form.setRange}
            idPrefix="wf-"
          />
        </Panel>
      )}

      <Button
        variant="teal"
        onClick={handleSubmit}
        disabled={!canRun}
        loading={running}
        className="w-full rounded-lg py-2.5 font-semibold"
      >
        {running ? "Running walk-forward…" : "Run walk-forward"}
      </Button>

      {!engineAvailable && <EngineUnavailableNote />}
    </div>
  );
}
