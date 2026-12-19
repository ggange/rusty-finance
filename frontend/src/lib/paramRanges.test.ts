import { describe, expect, it } from "vitest";
import { seedRanges, sweepableParams } from "./paramRanges";
import type { StrategyParamMeta } from "../types/api";

const params: StrategyParamMeta[] = [
  { name: "window", type: "integer", default: 10, min: 2 },
  { name: "mult", type: "number", default: 2, min: 0.5, step: 0.25 },
  { name: "mode", type: "choice", default: "sma", choices: ["sma", "ema"] },
  { name: "lag", type: "integer", default: 0, min: 0 },
];

describe("paramRanges", () => {
  it("sweeps numeric params only; a choice keeps its default", () => {
    expect(sweepableParams(params).map((p) => p.name)).toEqual(["window", "mult", "lag"]);
    expect(Object.keys(seedRanges(params))).toEqual(["window", "mult", "lag"]);
  });

  it("seeds the same default ranges as before", () => {
    const r = seedRanges(params);
    expect(r.window).toEqual({ min: 10, max: 30, step: 10 });
    expect(r.mult).toEqual({ min: 2, max: 4, step: 0.25 });
  });

  it("never seeds a zero step", () => {
    expect(seedRanges(params).lag.step).toBeGreaterThan(0);
  });
});
