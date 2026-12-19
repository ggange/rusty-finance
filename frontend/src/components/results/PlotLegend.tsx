import { PLOT_PALETTE } from "../../lib/chartTheme";

/** Colour for the i-th plotted series; PriceChart uses the same order. */
export function plotColor(i: number): string {
  return PLOT_PALETTE[i % PLOT_PALETTE.length];
}

/** Names the series a Python strategy plotted over the price chart. */
export function PlotLegend({ names }: { names: string[] }) {
  if (names.length === 0) return null;
  return (
    <ul className="mt-2 flex flex-wrap gap-3 text-xs text-slate-400">
      {names.map((n, i) => (
        <li key={n} className="flex items-center gap-1.5">
          <span
            aria-hidden
            className="inline-block h-0.5 w-4 rounded"
            style={{ backgroundColor: plotColor(i) }}
          />
          {n}
        </li>
      ))}
    </ul>
  );
}
