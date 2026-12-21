//! Bit-exact regression snapshots of every built-in strategy on real data.
//!
//! Recorded *before* the engine learned target positions, shorts and
//! fractional quantities, so the refactor can prove that the built-in
//! strategies' results did not move by a single bit.
//!
//! Each case is reduced to a canonical text projection — equity curve, trades,
//! metrics — and hashed. The projection deliberately ignores representation
//! (a trade's quantity is printed as an `f64` whether the engine stores `u32`
//! or `f64`; new result fields are not included), so a schema change that is
//! intended does not trip it, but any changed number does: floats are printed
//! with Rust's shortest round-trip formatting, which differs whenever a bit
//! does.
//!
//! **What is bit-exact, and what is not.** The equity curve and the trade log
//! come from `+ - * /` and `sqrt` alone, which IEEE 754 rounds identically on
//! every platform, so they are compared bit for bit. Metrics also pass through
//! `powf` (CAGR), `ln`/`exp`/`erf` (bootstrap intervals, the deflated Sharpe,
//! risk), whose last bit is the platform's libm's choice and differs between
//! macOS and glibc. Those are compared to 10 significant digits
//! ([`fuzzy`]): far below anything a metric could mean, far above libm noise.
//!
//! Regenerate (only when a change is *meant* to move results) with:
//!     UPDATE_SNAPSHOTS=1 cargo test -p backtesting --test snapshot_test

use std::collections::BTreeMap;
use std::fmt::Write as _;

use backtesting::bootstrap::BootstrapConfig;
use backtesting::data::{Candle, CSVDataSource, DataSource};
use backtesting::deflated::{deflate, DeflationConfig, Trial};
use backtesting::engine::{BacktestEngine, BacktestResult, FillTiming};
use backtesting::portfolio::{ExecutionCosts, Portfolio};
use backtesting::portfolio_backtest::{run_portfolio_with_policy, PortfolioAsset, RebalanceConfig, WeightPolicy};
use backtesting::strategy::bollinger_bands::BollingerBands;
use backtesting::strategy::ma::{MAType, MovingAverageCrossover};
use backtesting::strategy::macd::MACD;
use backtesting::strategy::rsi::RSI;
use backtesting::strategy::Strategy;
use backtesting::walkforward::run_walk_forward;
use serde_json::{json, Value};

const SNAPSHOT: &str = "tests/snapshots/builtin_strategies.json";

fn dataset(name: &str) -> Vec<Candle> {
    let path = format!("{}/../data/datasets/{name}.csv", env!("CARGO_MANIFEST_DIR"));
    CSVDataSource { file_path: path }.load().expect("dataset should load")
}

fn costs() -> ExecutionCosts {
    ExecutionCosts { commission_per_trade: 1.0, slippage_pct: 0.0005 }
}

/// (label, constructor) for every built-in strategy, at representative params.
type StrategyFactory = Box<dyn Fn() -> Box<dyn Strategy>>;

fn builtins() -> Vec<(&'static str, StrategyFactory)> {
    vec![
        ("ma_ema_10_30", Box::new(|| Box::new(MovingAverageCrossover::new(MAType::EMA, 10, 30)) as Box<dyn Strategy>)),
        ("ma_sma_20_50", Box::new(|| Box::new(MovingAverageCrossover::new(MAType::SMA, 20, 50)) as Box<dyn Strategy>)),
        ("ma_wma_5_20", Box::new(|| Box::new(MovingAverageCrossover::new(MAType::WMA, 5, 20)) as Box<dyn Strategy>)),
        ("rsi_14", Box::new(|| Box::new(RSI::new(14)) as Box<dyn Strategy>)),
        ("macd_12_26_9", Box::new(|| Box::new(MACD::new(12, 26, 9)) as Box<dyn Strategy>)),
        ("bbands_20_2", Box::new(|| Box::new(BollingerBands::new(20, 2.0)) as Box<dyn Strategy>)),
    ]
}

// ─── Canonical projection + stable hash ───────────────────────────────────────

/// FNV-1a, 64-bit: tiny, dependency-free and stable across Rust releases
/// (unlike `DefaultHasher`).
fn fnv1a(text: &str) -> String {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in text.as_bytes() {
        h ^= *b as u64;
        h = h.wrapping_mul(0x0000_0100_0000_01b3);
    }
    format!("{h:016x}")
}

/// Rounds every float to 10 significant digits, for values that went through
/// libm (see the module docs). Integers and strings are left alone.
fn fuzzy(v: Value) -> Value {
    match v {
        Value::Number(n) if n.is_f64() => Value::String(format!("{:.9e}", n.as_f64().unwrap())),
        Value::Array(a) => Value::Array(a.into_iter().map(fuzzy).collect()),
        Value::Object(o) => Value::Object(o.into_iter().map(|(k, v)| (k, fuzzy(v))).collect()),
        other => other,
    }
}

/// A libm-dependent value at 10 significant digits, serialized through
/// `Value`, whose maps are sorted, so a `HashMap` field's order can't matter.
fn fuzzy_json<T: serde::Serialize>(v: &T) -> String {
    fuzzy(serde_json::to_value(v).unwrap()).to_string()
}

fn project_result(r: &BacktestResult) -> String {
    let mut s = String::new();
    for p in &r.equity_curve {
        writeln!(s, "E {} {:?}", p.date, p.nav).unwrap();
    }
    for t in &r.trades {
        writeln!(
            s, "T {} {:?} {:?} {:?} {:?} {:?} {:?}",
            t.date, t.action, t.qty, t.price, t.commission, t.cash_after, t.pnl
        )
        .unwrap();
    }
    writeln!(s, "M {}", fuzzy_json(&r.metrics)).unwrap();
    // total_return is arithmetic; cagr goes through powf.
    writeln!(s, "B {:?} {}", r.benchmark.total_return, fuzzy_json(&r.benchmark.cagr)).unwrap();
    s
}

/// One recorded case: the hash that must match, plus a few readable numbers so
/// a mismatch says *what* moved. The numbers are strings: serde_json's default
/// float parsing does not round-trip every f64 exactly, and only the hash is
/// compared anyway.
fn case(projection: &str, metrics: &Value) -> Value {
    json!({
        "hash": fnv1a(projection),
        "sharpe_ratio": metrics["sharpe_ratio"].to_string(),
        "total_return": metrics["total_return"].to_string(),
        "trade_count": metrics["trade_count"].to_string(),
    })
}

// ─── Cases ────────────────────────────────────────────────────────────────────

fn run_one(strategy: Box<dyn Strategy>, candles: &[Candle], timing: FillTiming, boot: &BootstrapConfig) -> BacktestResult {
    let portfolio = Portfolio::new(10_000.0, "SNAP".to_string()).with_costs(costs());
    let mut engine = BacktestEngine::new(strategy, portfolio).with_fill_timing(timing);
    engine.run(candles);
    let mut result = engine.result();
    result.metrics = result.metrics.clone().with_uncertainty(&result.equity_curve, boot);
    result
}

fn all_cases() -> BTreeMap<String, Value> {
    let mut out = BTreeMap::new();
    let boot = BootstrapConfig::default();

    for ds in ["AAPL", "SPY"] {
        let candles = dataset(ds);
        for (label, make) in builtins() {
            for (tname, timing) in [("next_open", FillTiming::NextOpen), ("close", FillTiming::Close)] {
                let r = run_one(make(), &candles, timing, &boot);
                let m = serde_json::to_value(&r.metrics).unwrap();
                out.insert(format!("run/{ds}/{label}/{tname}"), case(&project_result(&r), &m));
            }
        }
    }

    // Walk-forward per family on AAPL.
    let candles = dataset("AAPL");
    let grids: Vec<(&str, Vec<Value>)> = vec![
        ("ma_sma", (5..=15).step_by(5).flat_map(|s| (30..=60).step_by(15).map(move |l| json!({"type":"ma_sma","short_window":s,"long_window":l}))).collect()),
        ("rsi", (6..=20).step_by(7).map(|p| json!({"type":"rsi","period":p})).collect()),
        ("macd", vec![json!({"type":"macd","fast_period":8,"slow_period":21,"signal_period":5}), json!({"type":"macd","fast_period":12,"slow_period":26,"signal_period":9})]),
        ("bollinger_bands", vec![json!({"type":"bollinger_bands","period":20,"std_dev_mult":2.0}), json!({"type":"bollinger_bands","period":30,"std_dev_mult":1.5})]),
    ];
    for (family, grid) in grids {
        let wf = run_walk_forward(&candles, &grid, 4, 0.7, "sharpe_ratio", 10_000.0, costs(), FillTiming::NextOpen, &boot)
            .expect("walk-forward should run");
        // Fold equity curves are covered bit-exact by the run cases above; the
        // folds' metrics and confidence intervals are libm-dependent.
        let text = fuzzy_json(&wf);
        out.insert(format!("walkforward/AAPL/{family}"), json!({ "hash": fnv1a(&text) }));
    }

    // A sweep grid and its deflated Sharpe.
    let mut trials_data = Vec::new();
    for s in [5usize, 10, 20] {
        for l in [30usize, 50, 100] {
            let r = run_one(Box::new(MovingAverageCrossover::new(MAType::SMA, s, l)), &candles, FillTiming::NextOpen, &BootstrapConfig::off());
            let rets: Vec<f64> = r.equity_curve.windows(2).map(|w| w[1].nav / w[0].nav - 1.0).collect();
            trials_data.push((r.metrics.sharpe_ratio, rets, r.metrics.trade_count));
        }
    }
    let trials: Vec<Trial> = trials_data.iter().map(|(sr, rets, n)| Trial { annualized_sharpe: *sr, returns: rets, trade_count: *n }).collect();
    let dsr = deflate(&trials, &DeflationConfig::default()).expect("deflation should compute");
    out.insert("sweep/AAPL/ma_sma/deflated".into(), json!({ "hash": fnv1a(&fuzzy_json(&dsr)) }));

    // A rebalanced, optimized three-asset portfolio.
    let assets: Vec<PortfolioAsset> = [("AAPL", 1.0), ("SPY", 1.0), ("MSFT", 2.0)]
        .into_iter()
        .map(|(sym, w)| PortfolioAsset { rules: Default::default(),
            symbol: sym.into(),
            weight: w,
            candles: dataset(sym),
            strategy: Box::new(MovingAverageCrossover::new(MAType::EMA, 10, 30)),
        })
        .collect();
    let rebalance: RebalanceConfig = serde_json::from_value(json!({"frequency": {"kind": "monthly"}})).unwrap();
    let policy: WeightPolicy = serde_json::from_value(json!({
        "kind": "dynamic", "lookback": 126,
        "optimizer": {"objective": "risk_parity", "shrinkage": 0.2, "max_weight": null, "max_iter": 500, "tol": 1e-9}
    })).unwrap();
    let pr = run_portfolio_with_policy(assets, 10_000.0, costs(), Some(rebalance), FillTiming::NextOpen, policy, &boot);
    let mut text = String::new();
    for p in &pr.equity_curve {
        writeln!(text, "E {} {:?}", p.date, p.nav).unwrap();
    }
    writeln!(text, "M {}", fuzzy_json(&pr.metrics)).unwrap();
    writeln!(text, "R {}", fuzzy_json(&pr.risk)).unwrap();
    for a in &pr.assets {
        text.push_str(&project_result(&a.result));
    }
    let m = serde_json::to_value(&pr.metrics).unwrap();
    out.insert("portfolio/AAPL+SPY+MSFT/ema_dynamic_rp".into(), case(&text, &m));

    out
}

#[test]
fn builtin_strategy_results_are_bit_identical_to_the_recorded_snapshot() {
    let actual = all_cases();
    let path = format!("{}/{SNAPSHOT}", env!("CARGO_MANIFEST_DIR"));

    if std::env::var("UPDATE_SNAPSHOTS").is_ok() {
        std::fs::create_dir_all(std::path::Path::new(&path).parent().unwrap()).unwrap();
        std::fs::write(&path, serde_json::to_string_pretty(&actual).unwrap() + "\n").unwrap();
        eprintln!("wrote {} cases to {SNAPSHOT}", actual.len());
        return;
    }

    let recorded: BTreeMap<String, Value> = serde_json::from_str(
        &std::fs::read_to_string(&path).unwrap_or_else(|_| panic!("missing {SNAPSHOT}; run with UPDATE_SNAPSHOTS=1")),
    )
    .unwrap();

    let mut diffs = Vec::new();
    for (name, want) in &recorded {
        match actual.get(name) {
            None => diffs.push(format!("{name}: case no longer produced")),
            Some(got) if got["hash"] != want["hash"] => diffs.push(format!("{name}:\n  recorded {want}\n  actual   {got}")),
            _ => {}
        }
    }
    for name in actual.keys().filter(|k| !recorded.contains_key(*k)) {
        diffs.push(format!("{name}: new case not in snapshot"));
    }
    assert!(diffs.is_empty(), "{} snapshot case(s) differ:\n{}", diffs.len(), diffs.join("\n"));
}
