import { Field } from "../ui/Field";
import { Select } from "../ui/Select";
import { StrategyParamField } from "./StrategyParamField";
import { useStrategyReload } from "../../hooks/useStrategies";
import type { ParamValue, StrategyMeta, StrategyType } from "../../types/api";

interface StrategyPickerProps {
  strategies: StrategyMeta[];
  strategyType: StrategyType | null;
  current: StrategyMeta | null;
  params: Record<string, ParamValue>;
  onTypeChange: (type: StrategyType) => void;
  onParam: (name: string, value: ParamValue) => void;
  /** Re-read the strategies folder. Defaults to the app's; hidden if neither. */
  onReload?: () => void;
  /** Prefix so ids stay unique when several assets each render a picker. */
  idPrefix?: string;
}

export function StrategyPicker({
  strategies,
  strategyType,
  current,
  params,
  onTypeChange,
  onParam,
  onReload,
  idPrefix = "",
}: StrategyPickerProps) {
  const contextReload = useStrategyReload();
  onReload = onReload ?? contextReload ?? undefined;
  const selectId = `${idPrefix}strategy-select`;
  const builtins = strategies.filter((s) => s.source !== "python");
  const mine = strategies.filter((s) => s.source === "python");

  const option = (s: StrategyMeta) => (
    <option key={s.type} value={s.type} disabled={Boolean(s.error)}>
      {s.error ? `${s.name} (failed to load)` : s.name}
    </option>
  );

  return (
    <div className="space-y-3">
      <Field label="Strategy" htmlFor={selectId}>
        <div className="flex items-center gap-2">
          <Select
            id={selectId}
            value={strategyType ?? ""}
            onChange={(e) => onTypeChange(e.target.value as StrategyType)}
          >
            {mine.length === 0 ? (
              builtins.map(option)
            ) : (
              <>
                <optgroup label="Built-in">{builtins.map(option)}</optgroup>
                <optgroup label="Your strategies">{mine.map(option)}</optgroup>
              </>
            )}
          </Select>
          {onReload && (
            <button
              type="button"
              onClick={onReload}
              title="Reload strategies"
              aria-label="Reload strategies"
              className="rounded border border-slate-700 px-2 py-1 text-xs text-slate-400 hover:text-slate-200"
            >
              ↻
            </button>
          )}
        </div>
      </Field>

      {current && <p className="text-xs text-slate-500">{current.description}</p>}

      {current?.source === "python" && (
        <p className="text-xs text-slate-500">
          {current.file && <code className="text-slate-400">{current.file}</code>}
          {!current.error && (
            <span>
              {" · "}
              {current.allow_short ? "long/short" : "long only"}
              {" · "}
              {current.asset_classes.join(", ")}
            </span>
          )}
        </p>
      )}

      {current?.error && (
        <pre
          role="alert"
          className="max-h-48 overflow-auto rounded border border-rose-900 bg-rose-950/40 p-2 text-xs text-rose-300"
        >
          {current.error}
        </pre>
      )}

      {current?.params.map((p) => (
        <StrategyParamField
          key={p.name}
          meta={p}
          idPrefix={idPrefix}
          value={params[p.name] ?? p.default}
          onChange={(v) => onParam(p.name, v)}
        />
      ))}
    </div>
  );
}
