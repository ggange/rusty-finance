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
import type { Dataset, StrategyMeta, SweepRequest } from "../../types/api";

interface SweepFormProps {
  strategies: StrategyMeta[];
  datasets: Dataset[];
  initialCash: number;
  commission: number;
  slippagePct: number;
  onRun: (req: SweepRequest, metric: string) => void;
  running: boolean;
  engineAvailable: boolean;
}

export function SweepForm({
  strategies,
  datasets,
  initialCash,
  commission,
  slippagePct,
  onRun,
  running,
  engineAvailable,
}: SweepFormProps) {
  const form = useGridSearchForm(strategies, datasets);
  // Blank means "deflate against this grid's own combination count", which is the
  // most the sweep can know on its own.
  const [trialsOverride, setTrialsOverride] = useState("");

  const variedCount = Object.values(form.paramRanges).filter((r) => r.min !== r.max).length;

  function handleSubmit() {
    if (!form.dataset || !form.strategyType) return;
    onRun(
      {
        dataset: form.dataset,
        strategy_type: form.strategyType,
        param_ranges: form.paramRanges,
        initial_cash: initialCash,
        commission,
        slippage_pct: slippagePct,
        fill_timing: form.fillTiming,
        deflation: {
          enabled: true,
          trials_override: trialsOverride.trim() === "" ? null : Number(trialsOverride),
        },
      },
      form.metric,
    );
  }

  const canRun = !!form.dataset && !!form.strategyType && engineAvailable && !running;

  return (
    <div className="space-y-4">
      <Panel title="Sweep settings">
        <div className="space-y-3">
          <GridSearchBaseFields
            form={form}
            strategies={strategies}
            datasets={datasets}
            idPrefix="sweep-"
            metricLabel="Metric"
          />

          <Field
            label="Trials to deflate against"
            htmlFor="sweep-trials"
            hint="Blank = this grid's combination count. Raise it to include searches this sweep cannot see — other strategies, other assets, earlier grids — since a deflated Sharpe from one grid is an upper bound on significance."
          >
            <Input
              id="sweep-trials"
              type="number"
              min={2}
              step={1}
              placeholder="grid size"
              value={trialsOverride}
              onChange={(e) => setTrialsOverride(e.target.value)}
            />
          </Field>

          <FillTimingField form={form} idPrefix="sweep-" />
        </div>
      </Panel>

      {form.selectedStrategy && (
        <Panel title="Parameter ranges">
          <p className="mb-3 text-xs text-slate-500">
            Set min = max to fix a parameter. Vary 1 param for a bar chart, 2 for a heatmap.
          </p>
          <ParamRangeGrid
            params={sweepableParams(form.selectedStrategy.params)}
            ranges={form.paramRanges}
            onChange={form.setRange}
            idPrefix="sweep-"
          />
          {variedCount > 2 && (
            <p className="mt-3 text-xs text-amber-400">
              Only 1 or 2 parameters can vary for a chart — set extras to min = max.
            </p>
          )}
        </Panel>
      )}

      <Button
        variant="violet"
        onClick={handleSubmit}
        disabled={!canRun || variedCount > 2}
        loading={running}
        className="w-full rounded-lg py-2.5 font-semibold"
      >
        {running ? "Running sweep…" : "Run sweep"}
      </Button>

      {!engineAvailable && <EngineUnavailableNote />}
    </div>
  );
}
