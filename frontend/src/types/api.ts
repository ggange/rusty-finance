// TypeScript mirror of the FastAPI contract in api/main.py.

// ─── Candle (lowercase keys the API expects) ────────────────────────────────
export interface Candle {
  date: string; // "YYYY-MM-DD"
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

// ─── Strategy selection (request side) ──────────────────────────────────────
export type BuiltinStrategyType = "ma_ema" | "ma_sma" | "ma_wma" | "rsi" | "macd" | "bollinger_bands";
/** A Python strategy from the strategies folder is keyed "py:<file>". */
export type PythonStrategyType = `py:${string}`;
export type StrategyType = BuiltinStrategyType | PythonStrategyType;

/** A strategy parameter's value: numeric, or a string for "choice" params. */
export type ParamValue = number | string;

export interface MAStrategy {
  type: "ma_ema" | "ma_sma" | "ma_wma";
  short_window: number;
  long_window: number;
}

export interface RSIStrategy {
  type: "rsi";
  period: number;
}

export interface MACDStrategy {
  type: "macd";
  fast_period: number;
  slow_period: number;
  signal_period: number;
}

export interface BollingerBandsStrategy {
  type: "bollinger_bands";
  period: number;
  std_dev_mult: number;
}

/** A Python strategy: its key plus its declared params. */
export type PythonStrategy = { type: PythonStrategyType } & Record<string, ParamValue>;

export type StrategyRequest =
  | MAStrategy
  | RSIStrategy
  | MACDStrategy
  | BollingerBandsStrategy
  | PythonStrategy;

// ─── /strategies registry (metadata, response side) ─────────────────────────
export interface StrategyParamMeta {
  name: string;
  type: "integer" | "number" | "choice";
  default: ParamValue;
  min?: number;
  max?: number;
  step?: number;
  /** The allowed values of a "choice" param. */
  choices?: ParamValue[];
  description?: string;
}

export type AssetClass = "equity" | "crypto";

export interface StrategyMeta {
  type: StrategyType;
  name: string; // human label, e.g. "EMA Crossover"
  description: string;
  params: StrategyParamMeta[];
  /** "builtin" is implemented in Rust; "python" is a file in strategies/. */
  source: "builtin" | "python";
  asset_classes: AssetClass[];
  allow_short: boolean;
  /** The traceback when a Python strategy's file failed to load. */
  error: string | null;
  /** Path of a Python strategy's file, relative to the repo. */
  file?: string | null;
}

export interface StrategiesResponse {
  strategies: StrategyMeta[];
}

// ─── /health ────────────────────────────────────────────────────────────────
export interface HealthResponse {
  status: "ok";
  engine: "available" | "unavailable";
}

// ─── fill_timing ────────────────────────────────────────────────────────────
export type FillTiming = "close" | "next_open";

// ─── /backtest request ──────────────────────────────────────────────────────
export interface BacktestRequest {
  strategy: StrategyRequest;
  candles: Candle[];
  initial_cash: number;
  commission: number;
  slippage_pct: number;
  fill_timing?: FillTiming;
}

// ─── /backtest response ─────────────────────────────────────────────────────
export interface EquityPoint {
  date: string;
  nav: number;
}

export type TradeAction = "Buy" | "Sell";

export interface Trade {
  date: string;
  action: TradeAction;
  /** Signed-size-free quantity: whole for equities, fractional for crypto. */
  qty: number;
  price: number;
  commission: number;
  cash_after: number;
  pnl: number | null; // null on Buy
}

/** A two-sided percentile interval plus the bootstrap standard error. */
export interface Interval {
  lo: number;
  hi: number;
  std_error: number;
}

/**
 * Bootstrap uncertainty on the metrics that are functions of the return path.
 *
 * Absent unless the request asked for it, and absent on the sweep grid by design.
 * Note what it does *not* cover: selecting parameters by arg-max over a grid, or
 * repeated trials across assets and folds.
 */
export interface MetricUncertainty {
  method: string;
  confidence: number;
  resamples: number;
  mean_block: number;
  seed: number;
  observations: number;
  sharpe_ratio: Interval;
  sortino_ratio: Interval;
  cagr: Interval;
  /**
   * Spread only, no endpoints. Block resampling destroys the multi-month trends
   * that produce deep drawdowns, so percentile endpoints here would be biased
   * toward optimism and mislead about direction.
   */
  max_drawdown_std_error: number;
}

export interface Metrics {
  total_return: number;
  cagr: number;
  annualized_volatility: number;
  max_drawdown: number;
  sharpe_ratio: number;
  sortino_ratio: number;
  win_rate: number | null;
  trade_count: number;
  uncertainty?: MetricUncertainty | null;
}

export interface Benchmark {
  total_return: number;
  cagr: number;
}

/** Signed position as a fraction of NAV on each bar: -1 fully short, +1 fully long. */
export interface ExposurePoint {
  date: string;
  exposure: number;
}

export interface PlotPoint {
  date: string;
  value: number;
}

export interface BacktestResponse {
  equity_curve: EquityPoint[];
  exposure: ExposurePoint[];
  /** Series a Python strategy recorded with self.plot(name, value). */
  plots?: Record<string, PlotPoint[]>;
  trades: Trade[];
  metrics: Metrics;
  benchmark: Benchmark;
  run_id?: number;
}

// ─── /datasets (server-side catalog) ────────────────────────────────────────
export interface Dataset {
  name: string; // file name, e.g. "AAPL.csv"
  symbol: string; // file stem, e.g. "AAPL"
  rows: number;
  start: string;
  end: string;
}

export interface DatasetsResponse {
  datasets: Dataset[];
}

export interface DatasetCandlesResponse {
  name: string;
  candles: Candle[];
}

// ─── /portfolio request ─────────────────────────────────────────────────────
export type AssetSource =
  | { kind: "dataset"; name: string }
  | { kind: "inline"; candles: Candle[] };

export interface PortfolioAssetRequest {
  symbol: string;
  weight: number;
  source: AssetSource;
  strategy: StrategyRequest;
}

export type RebalanceFrequency =
  | { kind: "monthly" }
  | { kind: "quarterly" }
  | { kind: "threshold"; threshold: number };

export interface RebalanceConfig {
  frequency: RebalanceFrequency;
}

// ─── Weight optimization ────────────────────────────────────────────────────
// Mirrors backtesting/src/optimize.rs and the WeightPolicy in
// portfolio_backtest.rs.

export type Objective =
  | "equal_weight"
  | "inverse_volatility"
  | "min_variance"
  | "risk_parity"
  | "max_sharpe";

/** Objectives needing mean returns, which estimate far less reliably than covariance. */
export const RETURN_DEPENDENT_OBJECTIVES: ReadonlySet<Objective> = new Set<Objective>([
  "max_sharpe",
]);

export interface OptimizerConfig {
  objective: Objective;
  /** Covariance shrinkage toward the diagonal, 0–1. */
  shrinkage: number;
  /** Per-position cap in (0, 1]; null = uncapped. */
  max_weight: number | null;
}

export type WeightPolicy =
  | { kind: "manual" }
  | { kind: "static"; optimizer: OptimizerConfig; warmup: number }
  | { kind: "dynamic"; optimizer: OptimizerConfig; lookback: number };

export type WeightPolicyKind = WeightPolicy["kind"];

/** One change of target weights during a run. */
export interface WeightSnapshot {
  date: string;
  weights: number[];
  expected_volatility?: number;
  risk_contribution?: number[];
}

export interface OptimizeRequest {
  datasets: string[];
  optimizer: OptimizerConfig;
  /** Trailing bars to estimate from; null uses all history. */
  lookback: number | null;
}

export interface OptimizeResponse {
  symbols: string[];
  observations: number;
  /** The window actually estimated over: the intersection of the datasets'
   *  dates, which is generally narrower than any one dataset's full range. */
  window: { start: string; end: string };
  weights: number[];
  expected_volatility: number;
  expected_return: number;
  risk_contribution: number[];
  iterations: number;
  hit_iteration_limit: boolean;
  uses_expected_returns: boolean;
}

export interface PortfolioRequest {
  assets: PortfolioAssetRequest[];
  initial_cash: number;
  commission: number;
  slippage_pct: number;
  benchmark_symbol?: string;
  rebalance?: RebalanceConfig;
  /** Omit (or "manual") to use the weight on each asset. */
  weight_policy?: WeightPolicy;
  fill_timing?: FillTiming;
}

// ─── /portfolio response ────────────────────────────────────────────────────
// Each asset flattens a BacktestResponse plus its allocation metadata.
export interface AssetResult extends BacktestResponse {
  symbol: string;
  weight: number;
  allocated_cash: number;
}

export interface RollingPoint {
  date: string;
  value: number;
}

export interface RiskMetrics {
  symbols: string[];
  correlation: number[][];
  covariance: number[][];
  asset_volatility: number[];
  asset_beta: number[];
  contribution_to_risk: number[];
  rolling_volatility: RollingPoint[];
  var_95: number;
  cvar_95: number;
  var_99: number;
  cvar_99: number;
}

export interface PortfolioResponse {
  equity_curve: EquityPoint[];
  metrics: Metrics;
  benchmark: Benchmark;
  risk: RiskMetrics;
  assets: AssetResult[];
  external_benchmark_curve?: EquityPoint[];
  rebalance_dates?: string[];
  /** Present when a solving weight policy was used; one entry per solve. */
  weight_history?: WeightSnapshot[];
  run_id?: number;
}

// ─── /sweep ─────────────────────────────────────────────────────────────────
export interface ParamRange {
  min: number;
  max: number;
  step: number;
}

export interface DeflationConfig {
  enabled?: boolean;
  /**
   * Trials to deflate against; null uses the grid's own combination count. Raise
   * it for searches this sweep cannot see. Values below the grid size are a 422.
   */
  trials_override?: number | null;
}

export interface SweepRequest {
  dataset: string;
  strategy_type: string;
  param_ranges: Record<string, ParamRange>;
  initial_cash: number;
  commission: number;
  slippage_pct: number;
  fill_timing?: FillTiming;
  deflation?: DeflationConfig;
}

export interface SweepPoint {
  params: Record<string, number>;
  metrics: Metrics;
}

/**
 * Deflated Sharpe Ratio for the grid's best cell (Bailey & López de Prado 2014).
 *
 * A property of the *search*, not of any one cell, which is why it arrives as a
 * sibling of `results` rather than as a field on a `SweepPoint`. It is the
 * counterpart to `MetricUncertainty`: an interval cannot fix selection bias,
 * because a band around a selected maximum has no valid frequentist reading.
 *
 * Every Sharpe-dimensioned field is annualised, matching the rest of the UI.
 */
export interface SelectionCorrection {
  method: string;
  /** N: the trial count deflated against. */
  trials: number;
  /** Grid cells with a finite Sharpe. Equals `trials` unless overridden. */
  trials_run: number;
  trials_that_traded: number;
  trials_overridden: boolean;
  /** Index into `results`. */
  best_index: number;
  /** Above one means the search did not really select this cell. */
  tied_at_best: number;
  /** T: return observations in the winning cell. */
  observations: number;
  sharpe_ratio: number;
  trial_sharpe_std_dev: number;
  /** SR*: the Sharpe the best of N trials reaches with no skill at all. */
  expected_max_sharpe: number;
  skewness: number;
  /** Non-excess: 3.0 for a normal sample. */
  kurtosis: number;
  /** PSR(0): the uncorrected probability the true Sharpe exceeds zero. */
  probabilistic_sharpe: number;
  /** PSR(SR*): the headline. Below ~0.95 the winner is not distinguishable from luck. */
  deflated_sharpe: number;
  /** Fewer than half the cells ever traded, so the trial spread is an artefact. */
  degenerate_trials_dominate: boolean;
}

export interface SweepResponse {
  results: SweepPoint[];
  /** Null when deflation is disabled, or when the grid is too small to deflate. */
  selection?: SelectionCorrection | null;
}

// ─── /runs ──────────────────────────────────────────────────────────────────
// The scheduler writes its cycle summaries into the same `runs` table
// (api/scheduler.py), so this list interleaves backtests with tick summaries.
export type RunKind = "backtest" | "portfolio" | "scheduled_tick";

export interface RunListItem {
  id: number;
  created_at: string;
  kind: RunKind;
  config: BacktestRequest | PortfolioRequest | Record<string, unknown>;
}

export interface RunDetail extends RunListItem {
  result: BacktestResponse | PortfolioResponse | ScheduleCycle;
}

export interface RunsResponse {
  runs: RunListItem[];
}

// ─── /walkforward ───────────────────────────────────────────────────────────
export interface WalkForwardRequest {
  dataset: string;
  strategy_type: string;
  param_ranges: Record<string, ParamRange>;
  n_windows?: number;
  train_frac?: number;
  metric?: string;
  initial_cash?: number;
  commission?: number;
  slippage_pct?: number;
  fill_timing?: FillTiming;
}

export interface DateRange {
  start: string;
  end: string;
}

export interface WalkForwardFold {
  window_index: number;
  train_range: DateRange;
  test_range: DateRange;
  best_params: Record<string, number>;
  train_metrics: Metrics;
  test_metrics: Metrics;
  /** How many grid combos matched the winning train score. 1 = a clean win;
   *  higher means the metric could not discriminate and `best_params` was not
   *  really chosen; 0 means nothing was selectable. */
  tied_candidates: number;
}

export interface WalkForwardResponse {
  folds: WalkForwardFold[];
  /**
   * Metrics for every fold's out-of-sample returns stitched into one series.
   *
   * The honest headline for a walk-forward run, and not the average of the
   * per-fold numbers: averaging treats each fold as an independent observation,
   * pooling treats the sequence as the single dependent return path it is.
   */
  oos_metrics?: Metrics | null;
}

// ─── /trade/* — the live trading loop ───────────────────────────────────────
// Mirrors api/trading.py, api/scheduler.py, api/risk.py and api/broker.py.

/** Express an item's signal through long calls/puts. Paper only; not backtested. */
export interface OptionsLeg {
  dte_min: number;
  dte_max: number;
  moneyness_pct: number;
  roll_dte: number;
}

export interface TradePlanItem {
  dataset: string;
  strategy: StrategyRequest;
  cash_allocation: number;
  /** Consent to go short when the strategy targets below zero (never crypto). */
  allow_short?: boolean;
  /** Skip rebalances worth at most this fraction of the allocation. */
  rebalance_band?: number | null;
  options?: OptionsLeg | null;
}

export interface TradePlan {
  plan_id: string;
  created_at: string;
  updated_at: string;
  enabled: boolean;
  items: TradePlanItem[];
}

export interface TradePlansResponse {
  plans: TradePlan[];
}

export interface TradePlanRequest {
  plan_id: string;
  items: TradePlanItem[];
  enabled: boolean;
}

/** The three guardrail fields; null means "no limit for this field". */
export interface RiskLimits {
  max_position_value: number | null;
  max_daily_loss: number | null;
  max_daily_orders: number | null;
}

export interface RiskLimitsRow extends RiskLimits {
  plan_id: string;
  updated_at: string;
}

export interface RiskLimitsRequest extends Partial<RiskLimits> {
  plan_id: string;
}

export interface LimitsListResponse {
  limits: RiskLimitsRow[];
}

/**
 * Limits for one plan. `effective` is what the loop actually enforces: the
 * plan's own row layered field-by-field over the global row.
 */
export interface LimitsForPlan {
  plan_id: string;
  effective: RiskLimits;
  plan: RiskLimitsRow | null;
  global: RiskLimitsRow | null;
}

export interface KillSwitch {
  engaged: boolean;
  reason: string | null;
  updated_at: string | null;
}

/** Order status as reported by the venue. */
export type OrderStatus =
  | "accepted"
  | "partially_filled"
  | "filled"
  | "rejected"
  | "canceled";

export interface OrderRow {
  id: number;
  created_at: string;
  updated_at: string;
  plan_id: string;
  symbol: string;
  strategy: string;
  side: "buy" | "sell";
  qty: number;
  broker: string;
  broker_order_id: string;
  status: OrderStatus;
  filled_qty: number;
  avg_fill_price: number;
  reason: string | null;
  intent_id: number | null;
}

export interface OrdersResponse {
  orders: OrderRow[];
}

export interface IntentRow {
  id: number;
  created_at: string;
  plan_id: string;
  symbol: string;
  strategy: string;
  side: "buy" | "sell";
  qty: number;
  price: number;
  signal: string;
  reason: string | null;
  status: string;
  realized_pnl: number | null;
}

export interface IntentsResponse {
  intents: IntentRow[];
}

export interface PositionRow {
  plan_id: string;
  symbol: string;
  strategy: string;
  qty: number;
  avg_price: number;
  updated_at: string;
}

export interface PositionsResponse {
  positions: PositionRow[];
}

export interface BrokerOrder {
  broker_order_id: string;
  status: OrderStatus;
  filled_qty: number;
  avg_fill_price: number;
  reason: string | null;
  ts: string;
}

export interface TradeIntent {
  side: "buy" | "sell";
  qty: number;
  price: number;
  reason: string;
  status: string;
  allowed: boolean;
  rejected_reason: string | null;
  realized_pnl: number | null;
  order: BrokerOrder | null;
}

export interface TickItemResult {
  symbol: string;
  asset_class?: AssetClass;
  /** "target" for Python strategies; null when the item was skipped. */
  signal: "buy" | "sell" | "hold" | "target" | null;
  /** A Python strategy's standing target in [-1, 1]. */
  target?: number | null;
  date: string | null;
  close: number | null;
  /** Null when the signal produced no action (e.g. hold, or already flat). */
  intent: TradeIntent | null;
  /** Why nothing was decided, e.g. reconciliation drift at a real venue. */
  skipped?: string;
  /** "option" when the item trades through an options leg. */
  instrument?: "option";
  /** An options item's orders (a close and an open, when rolling or flipping). */
  orders?: Array<Record<string, unknown>>;
}

export interface DriftRow {
  symbol: string;
  ledger_qty: number;
  broker_qty: number;
  delta: number;
}

export interface ReconcileResult {
  broker: string;
  in_sync: boolean;
  checked: number;
  drift: DriftRow[];
}

export interface SyncedOrder {
  order_id: number;
  symbol: string;
  from: OrderStatus;
  to: OrderStatus;
  newly_filled: number;
}

export interface TickResult {
  plan_id: string;
  results: TickItemResult[];
  positions: PositionRow[];
  limits: RiskLimits;
  kill_switch: KillSwitch;
  synced_orders: SyncedOrder[];
  reconciliation: ReconcileResult;
}

export interface TradeTickRequest {
  plan_id: string;
  items?: TradePlanItem[];
}

export interface RefreshResult {
  ticker: string;
  status: "ok" | "no_data" | "error";
  added?: number;
  total?: number;
  start?: string;
  end?: string;
  error?: string;
}

/** One plan's outcome inside a scheduled cycle. */
export type CyclePlanResult =
  | (TickResult & { status: "ok" })
  | { plan_id: string; status: "error"; error: string };

export interface ScheduleCycle {
  started_at: string;
  finished_at: string;
  refreshed: RefreshResult[];
  plans_run: number;
  plans_failed: number;
  intents_emitted: number;
  results: CyclePlanResult[];
}

export interface CronConfig {
  day_of_week: string;
  hour: number;
  minute: number;
  timezone: string;
}

export interface ScheduleStatus {
  enabled: boolean;
  running: boolean;
  refresh_data: boolean;
  cron: CronConfig;
  next_run: string | null;
  /** The most recent `scheduled_tick` run row, result included. */
  last_run: (RunListItem & { result: ScheduleCycle }) | null;
}

export interface BrokerInfo {
  kind: string;
  slippage: number;
  fill_ratio: number;
  name: string;
  /** True when orders can move real money. */
  is_live: boolean;
  /**
   * True when fills are computed by us, not reported by a venue. The
   * close-based slippage figure is circular when this is true. A paper venue
   * (e.g. Alpaca paper) is neither live nor simulated.
   */
  simulated: boolean;
  /** Whether the fail-closed risk check applies (risk limits must be set). */
  requires_limits: boolean;
}

export interface BpsSummary {
  samples: number;
  mean: number | null;
  worst: number | null;
}

export interface SoakReport {
  plan_id: string | null;
  orders: number;
  filled: number;
  rejected: number;
  /** Filled qty over requested qty; null when nothing was requested. */
  fill_rate: number | null;
  /** Fill vs the signal bar's close. Positive = worse than assumed. */
  slippage_bps: BpsSummary & {
    note: string;
    /** Fill vs the next bar's open — what the backtest's next_open assumes. */
    vs_next_open: BpsSummary & { note: string };
  };
  realized_pnl: number;
}

// FastAPI error envelope (422 has a detail array; 503 has a detail string).
export interface ApiErrorBody {
  detail?:
    | string
    | Array<{ loc: (string | number)[]; msg: string; type: string }>
    /** A user strategy raised: its message and its own Python traceback. */
    | { message: string; traceback: string };
}
