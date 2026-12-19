import {
  Area,
  AreaChart,
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  AXIS_TICK,
  CHART_MARGIN,
  GRID,
  GRID_DASH,
  SERIES,
  TOOLTIP_STYLE,
} from "../../lib/chartTheme";
import { formatPct } from "../../lib/format";
import type { ExposurePoint } from "../../types/api";

/** Below this, a position is treated as flat (whole-share rounding residue). */
const FLAT = 1e-9;

export interface ExposureSummary {
  long: number;
  short: number;
  flat: number;
  max: number;
  min: number;
}

/** Share of bars spent long, short and flat, plus the extremes. */
export function summarizeExposure(points: ExposurePoint[]): ExposureSummary {
  const n = points.length || 1;
  let long = 0;
  let short = 0;
  let max = 0;
  let min = 0;
  for (const { exposure: e } of points) {
    if (e > FLAT) long += 1;
    else if (e < -FLAT) short += 1;
    max = Math.max(max, e);
    min = Math.min(min, e);
  }
  return { long: long / n, short: short / n, flat: (points.length - long - short) / n, max, min };
}

interface ExposureChartProps {
  exposure: ExposurePoint[];
}

/** Position over time as a signed fraction of equity. */
export function ExposureChart({ exposure }: ExposureChartProps) {
  const s = summarizeExposure(exposure);
  const hasShort = s.short > 0;

  return (
    <div>
      <div className="h-32 w-full">
        <ResponsiveContainer>
          <AreaChart data={exposure} margin={CHART_MARGIN}>
            <CartesianGrid strokeDasharray={GRID_DASH} stroke={GRID} />
            <XAxis dataKey="date" tick={AXIS_TICK} minTickGap={40} />
            <YAxis
              tick={AXIS_TICK}
              width={56}
              tickFormatter={(v) => formatPct(v, 0)}
              domain={[hasShort ? -1 : 0, 1]}
            />
            {hasShort && <ReferenceLine y={0} stroke={GRID} />}
            <Tooltip contentStyle={TOOLTIP_STYLE} formatter={(v: number) => formatPct(v)} />
            <Area
              type="stepAfter"
              dataKey="exposure"
              name="Exposure"
              stroke={SERIES.primary}
              strokeWidth={1.5}
              fill={SERIES.primary}
              fillOpacity={0.2}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <p className="mt-1 text-xs text-slate-500">
        Long {formatPct(s.long, 0)} of bars
        {hasShort && <>, short {formatPct(s.short, 0)}</>}, flat {formatPct(s.flat, 0)}.
      </p>
    </div>
  );
}
