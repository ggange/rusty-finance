import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PlanEditor } from "./PlanEditor";
import { api } from "../../lib/apiClient";
import type { StrategyMeta, TradePlan } from "../../types/api";

const strategies: StrategyMeta[] = [{
  type: "py:mine", name: "Mine", description: "", source: "python",
  asset_classes: ["equity"], allow_short: true, error: null, params: [],
}];

const plan: TradePlan = {
  plan_id: "p", created_at: "", updated_at: "", enabled: true,
  items: [{ dataset: "AAPL.csv", strategy: { type: "py:mine" }, cash_allocation: 5000 }],
};

function setup() {
  const save = vi.spyOn(api.trade, "savePlan").mockResolvedValue(plan as never);
  render(
    <PlanEditor
      plans={[plan]} planId="p" onPlanId={vi.fn()}
      datasets={[{ name: "AAPL.csv", symbol: "AAPL", rows: 1, start: "", end: "" } as never]}
      strategies={strategies} busy={false}
      act={(fn) => fn()}
    />,
  );
  return save;
}

describe("PlanEditor", () => {
  it("saves short consent and an options leg, and warns that options aren't backtested", async () => {
    const save = setup();
    fireEvent.click(screen.getByLabelText(/allow short/i));
    fireEvent.click(screen.getByLabelText(/trade via options/i));
    expect(screen.getByText(/not backtested/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/min dte/i), { target: { value: "30" } });
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await Promise.resolve();
    const item = save.mock.calls[0][0].items[0];
    expect(item.allow_short).toBe(true);
    expect(item.options).toEqual({ dte_min: 30, dte_max: 45, moneyness_pct: 0, roll_dte: 7 });
  });

  it("leaves both off by default", async () => {
    const save = setup();
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await Promise.resolve();
    const item = save.mock.calls[0][0].items[0];
    expect(item.allow_short).toBe(false);
    expect(item.options).toBeNull();
  });
});
