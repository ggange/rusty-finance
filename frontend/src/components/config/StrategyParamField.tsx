import { Field } from "../ui/Field";
import { Input } from "../ui/Input";
import { Select } from "../ui/Select";
import type { ParamValue, StrategyParamMeta } from "../../types/api";

interface StrategyParamFieldProps {
  meta: StrategyParamMeta;
  value: ParamValue;
  onChange: (value: ParamValue) => void;
  /** Prefix so ids stay unique when several assets render the same param. */
  idPrefix?: string;
}

function prettify(name: string): string {
  return name
    .split("_")
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

export function StrategyParamField({
  meta,
  value,
  onChange,
  idPrefix = "",
}: StrategyParamFieldProps) {
  const id = `${idPrefix}${meta.name}`;

  if (meta.type === "choice") {
    const choices = meta.choices ?? [];
    return (
      <Field label={prettify(meta.name)} hint={meta.description} htmlFor={id}>
        <Select
          id={id}
          value={String(value)}
          onChange={(e) => {
            // Hand back the declared value, not its string form, so a numeric
            // choice stays a number.
            const picked = choices.find((c) => String(c) === e.target.value);
            onChange(picked ?? e.target.value);
          }}
        >
          {choices.map((c) => (
            <option key={String(c)} value={String(c)}>
              {String(c)}
            </option>
          ))}
        </Select>
      </Field>
    );
  }

  const num = typeof value === "number" ? value : Number(value);
  return (
    <Field label={prettify(meta.name)} hint={meta.description} htmlFor={id}>
      <Input
        id={id}
        type="number"
        min={meta.min}
        max={meta.max}
        step={meta.step ?? (meta.type === "number" ? 0.5 : 1)}
        value={Number.isFinite(num) ? num : ""}
        onChange={(e) => {
          const v = Number(e.target.value);
          onChange(meta.type === "number" ? v : Math.trunc(v));
        }}
      />
    </Field>
  );
}
