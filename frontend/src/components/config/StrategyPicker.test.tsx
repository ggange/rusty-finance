import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { StrategyPicker } from "./StrategyPicker";
import { StrategyReloadContext } from "../../hooks/useStrategies";
import type { StrategyMeta } from "../../types/api";

const builtin: StrategyMeta = {
  type: "rsi", name: "RSI", description: "Oversold/overbought.", source: "builtin",
  asset_classes: ["crypto", "equity"], allow_short: false, error: null,
  params: [{ name: "period", type: "integer", default: 14, min: 2 }],
};
const mine: StrategyMeta = {
  type: "py:mine", name: "My strategy", description: "Mine.", source: "python",
  asset_classes: ["equity"], allow_short: true, error: null, file: "strategies/mine.py",
  params: [
    { name: "window", type: "integer", default: 50, min: 2 },
    { name: "mode", type: "choice", default: "sma", choices: ["sma", "ema"] },
  ],
};
const broken: StrategyMeta = {
  type: "py:broken", name: "py:broken", description: "", source: "python",
  asset_classes: [], allow_short: false, error: "Traceback ...\nNameError: name 'x' is not defined",
  file: "strategies/broken.py", params: [],
};

function renderPicker(current: StrategyMeta, extra: Partial<Parameters<typeof StrategyPicker>[0]> = {}) {
  const props = {
    strategies: [builtin, mine, broken],
    strategyType: current.type,
    current,
    params: {},
    onTypeChange: vi.fn(),
    onParam: vi.fn(),
    ...extra,
  };
  render(<StrategyPicker {...props} />);
  return props;
}

describe("StrategyPicker", () => {
  it("groups the user's Python strategies apart from the built-ins", () => {
    renderPicker(builtin);
    expect(screen.getByRole("group", { name: "Built-in" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Your strategies" })).toBeInTheDocument();
  });

  it("disables a strategy whose file failed to load", () => {
    renderPicker(builtin);
    const opt = screen.getByRole("option", { name: /py:broken/ }) as HTMLOptionElement;
    expect(opt.disabled).toBe(true);
  });

  it("shows a selected broken strategy's traceback", () => {
    renderPicker(broken);
    expect(screen.getByText(/NameError: name 'x' is not defined/)).toBeInTheDocument();
  });

  it("renders a choice param as a select and reports the chosen string", () => {
    const props = renderPicker(mine);
    const select = screen.getByLabelText("Mode") as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "ema" } });
    expect(props.onParam).toHaveBeenCalledWith("mode", "ema");
  });

  it("names the source file of a Python strategy and whether it can short", () => {
    renderPicker(mine);
    expect(screen.getByText("strategies/mine.py")).toBeInTheDocument();
    expect(screen.getByText(/long\/short/i)).toBeInTheDocument();
  });

  it("offers a reload when a handler is given", () => {
    const onReload = vi.fn();
    renderPicker(builtin, { onReload });
    fireEvent.click(screen.getByRole("button", { name: /reload strategies/i }));
    expect(onReload).toHaveBeenCalled();
  });

  it("uses the app's reload when none is passed", () => {
    const reload = vi.fn();
    render(
      <StrategyReloadContext.Provider value={reload}>
        <StrategyPicker
          strategies={[builtin]} strategyType="rsi" current={builtin}
          params={{}} onTypeChange={vi.fn()} onParam={vi.fn()}
        />
      </StrategyReloadContext.Provider>,
    );
    fireEvent.click(screen.getByRole("button", { name: /reload strategies/i }));
    expect(reload).toHaveBeenCalled();
  });
});
