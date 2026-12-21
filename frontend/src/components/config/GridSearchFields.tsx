import { Field } from "../ui/Field";
import { Select } from "../ui/Select";
import { METRIC_OPTIONS } from "../../lib/metrics";
import type { GridSearchForm } from "../../state/useGridSearchForm";
import type { Dataset, FillTiming, StrategyMeta, StrategyType } from "../../types/api";

// Fields shared by the grid-search forms (Sweep, Walk-forward). Each form lays
// out its own settings around these.

interface BaseFieldsProps {
  form: GridSearchForm;
  strategies: StrategyMeta[];
  datasets: Dataset[];
  /** Prefix for element ids, so two forms on one page don't collide. */
  idPrefix: string;
  /** How the form uses the metric: "Metric" for a sweep, "Optimise by" for walk-forward. */
  metricLabel: string;
}

/** Dataset, strategy and ranking-metric selects. */
export function GridSearchBaseFields({
  form, strategies, datasets, idPrefix, metricLabel,
}: BaseFieldsProps) {
  return (
    <>
      <Field label="Dataset" htmlFor={`${idPrefix}dataset`}>
        <Select
          id={`${idPrefix}dataset`}
          value={form.dataset}
          onChange={(e) => form.setDataset(e.target.value)}
        >
          {datasets.map((d) => (
            <option key={d.name} value={d.name}>
              {d.symbol}
            </option>
          ))}
        </Select>
      </Field>

      <Field label="Strategy" htmlFor={`${idPrefix}strategy`}>
        <Select
          id={`${idPrefix}strategy`}
          value={form.strategyType}
          onChange={(e) => form.setStrategyType(e.target.value as StrategyType)}
        >
          {strategies.map((s) => (
            <option key={s.type} value={s.type}>
              {s.name}
            </option>
          ))}
        </Select>
      </Field>

      <Field label={metricLabel} htmlFor={`${idPrefix}metric`}>
        <Select
          id={`${idPrefix}metric`}
          value={form.metric}
          onChange={(e) => form.setMetric(e.target.value)}
        >
          {METRIC_OPTIONS.map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </Select>
      </Field>
    </>
  );
}

/** When a signal's order fills: the next bar's open, or the signal bar's close. */
export function FillTimingField({ form, idPrefix }: { form: GridSearchForm; idPrefix: string }) {
  return (
    <Field label="Fill timing" htmlFor={`${idPrefix}fill-timing`} hint="Next open = realistic; Close = legacy">
      <Select
        id={`${idPrefix}fill-timing`}
        value={form.fillTiming}
        onChange={(e) => form.setFillTiming(e.target.value as FillTiming)}
      >
        <option value="next_open">Next open (realistic)</option>
        <option value="close">Close (legacy)</option>
      </Select>
    </Field>
  );
}

export function EngineUnavailableNote() {
  return (
    <p className="text-center text-xs text-amber-400">
      Engine unavailable — run <code>maturin develop --release</code> in backtesting-py.
    </p>
  );
}
