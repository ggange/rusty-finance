import type { ParamRange, StrategyParamMeta } from "../types/api";

/** Params a sweep can range over. "choice" params keep their default. */
export function sweepableParams(params: StrategyParamMeta[]): StrategyParamMeta[] {
  return params.filter((p) => p.type !== "choice" && typeof p.default === "number");
}

/** A starting grid per numeric param: default up to 3× (integers) or 2× (floats). */
export function seedRanges(params: StrategyParamMeta[]): Record<string, ParamRange> {
  const ranges: Record<string, ParamRange> = {};
  for (const p of sweepableParams(params)) {
    const d = p.default as number;
    if (p.type === "integer") {
      const step = Math.max(1, Math.abs(d));
      ranges[p.name] = { min: d, max: d === 0 ? 3 : d * 3, step };
    } else {
      ranges[p.name] = { min: d, max: d * 2, step: p.step ?? 0.5 };
    }
  }
  return ranges;
}
