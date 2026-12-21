import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SweepForm } from "../sweep/SweepForm";
import { WalkForwardForm } from "../walkforward/WalkForwardForm";
import type { Dataset, StrategyMeta } from "../../types/api";

// The Sweep and Walk-forward forms share their dataset / strategy / metric /
// fill-timing state and fields; each adds its own settings on top.

const rsi: StrategyMeta = {
  type: "rsi", name: "RSI", description: "", source: "builtin",
  asset_classes: ["equity"], allow_short: false, error: null,
  params: [{ name: "period", type: "integer", default: 14, min: 2 }],
};
const ma: StrategyMeta = {
  type: "ma_sma", name: "SMA crossover", description: "", source: "builtin",
  asset_classes: ["equity"], allow_short: false, error: null,
  params: [
    { name: "short_window", type: "integer", default: 10, min: 1 },
    { name: "long_window", type: "integer", default: 30, min: 2 },
  ],
};
const datasets: Dataset[] = [
  { name: "AAPL.csv", symbol: "AAPL", rows: 10, start: "2024-01-01", end: "2024-01-10" },
  { name: "SPY.csv", symbol: "SPY", rows: 10, start: "2024-01-01", end: "2024-01-10" },
];
const common = {
  strategies: [rsi, ma], datasets, initialCash: 10_000, commission: 1, slippagePct: 0.001,
  running: false, engineAvailable: true,
};

function sweep() {
  const onRun = vi.fn();
  render(<SweepForm {...common} onRun={onRun} />);
  return onRun;
}

function walkForward() {
  const onRun = vi.fn();
  render(<WalkForwardForm {...common} onRun={onRun} />);
  return onRun;
}

describe("SweepForm", () => {
  it("submits the seeded grid, costs, deflation and next-open fills by default", () => {
    const onRun = sweep();
    fireEvent.click(screen.getByRole("button", { name: /run sweep/i }));
    expect(onRun).toHaveBeenCalledWith(
      {
        dataset: "AAPL.csv",
        strategy_type: "rsi",
        param_ranges: { period: { min: 14, max: 42, step: 14 } },
        initial_cash: 10_000,
        commission: 1,
        slippage_pct: 0.001,
        fill_timing: "next_open",
        deflation: { enabled: true, trials_override: null },
      },
      "sharpe_ratio",
    );
  });

  it("lets the sweep fill at the close, like walk-forward can", () => {
    const onRun = sweep();
    fireEvent.change(screen.getByLabelText(/^Fill timing/), { target: { value: "close" } });
    fireEvent.click(screen.getByRole("button", { name: /run sweep/i }));
    expect(onRun.mock.calls[0][0].fill_timing).toBe("close");
  });

  it("re-seeds the grid when the strategy changes", () => {
    const onRun = sweep();
    fireEvent.change(screen.getByLabelText("Strategy"), { target: { value: "ma_sma" } });
    fireEvent.click(screen.getByRole("button", { name: /run sweep/i }));
    expect(onRun.mock.calls[0][0].param_ranges).toEqual({
      short_window: { min: 10, max: 30, step: 10 },
      long_window: { min: 30, max: 90, step: 30 },
    });
  });
});

describe("WalkForwardForm", () => {
  it("submits folds, the optimised metric and the chosen fill timing", () => {
    const onRun = walkForward();
    fireEvent.change(screen.getByLabelText("Dataset"), { target: { value: "SPY.csv" } });
    fireEvent.change(screen.getByLabelText(/^Fill timing/), { target: { value: "close" } });
    fireEvent.click(screen.getByRole("button", { name: /run walk-forward/i }));
    expect(onRun).toHaveBeenCalledWith({
      dataset: "SPY.csv",
      strategy_type: "rsi",
      param_ranges: { period: { min: 14, max: 42, step: 14 } },
      n_windows: 5,
      train_frac: 0.7,
      metric: "sharpe_ratio",
      initial_cash: 10_000,
      commission: 1,
      slippage_pct: 0.001,
      fill_timing: "close",
    });
  });

  it("re-seeds the grid when the strategy changes", () => {
    const onRun = walkForward();
    fireEvent.change(screen.getByLabelText("Strategy"), { target: { value: "ma_sma" } });
    fireEvent.click(screen.getByRole("button", { name: /run walk-forward/i }));
    expect(onRun.mock.calls[0][0].param_ranges).toHaveProperty("long_window");
  });
});

describe.each([
  ["SweepForm", SweepForm],
  ["WalkForwardForm", WalkForwardForm],
] as const)("%s without the engine", (_name, Form) => {
  it("can't run, and says how to build an optimised engine", () => {
    render(<Form {...common} engineAvailable={false} onRun={vi.fn()} />);
    expect(screen.getByRole("button", { name: /run/i })).toBeDisabled();
    // The command sits in a <code> inside the sentence.
    expect(document.body.textContent).toMatch(/run maturin develop --release in backtesting-py/);
  });
});
