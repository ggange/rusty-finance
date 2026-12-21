use chrono::NaiveDate;
use serde::{Deserialize, Serialize};
use crate::strategy::Signal;

// ─── Asset-class rules ───────────────────────────────────────────────────────

/// How a quantity is rounded before it is traded.
///
/// Always toward zero, so a rounded position never exceeds what was asked for
/// (or what cash allows).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum LotRule {
    /// Whole units only — equities. The engine's original behaviour.
    Whole,
    /// Multiples of `increment` — crypto (e.g. 1e-8 BTC).
    Fractional { increment: f64 },
}

impl LotRule {
    /// Round `qty` toward zero to a tradable amount.
    pub fn round(&self, qty: f64) -> f64 {
        match *self {
            // `trunc` equals the engine's former `as u32` cast for every
            // in-range positive value, which keeps built-in results bit-exact.
            LotRule::Whole => qty.trunc(),
            LotRule::Fractional { increment } => {
                // Division by a decimal increment lands a hair under a whole
                // lot count more often than not (0.29 / 0.01 = 28.999…96), and
                // a bare `trunc` would then drop a lot. Snap to the nearest
                // count when it's within float noise; truncate otherwise.
                let lots = qty / increment;
                let nearest = lots.round();
                let snapped = if (lots - nearest).abs() <= 1e-9 * nearest.abs().max(1.0) {
                    nearest
                } else {
                    lots.trunc()
                };
                snapped * increment
            }
        }
    }

    /// Smallest tradable amount.
    pub fn min_qty(&self) -> f64 {
        match *self {
            LotRule::Whole => 1.0,
            LotRule::Fractional { increment } => increment,
        }
    }
}

/// What differs between asset classes, as far as the engine is concerned.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct AssetRules {
    /// Bars per year, for annualizing returns, volatility, Sharpe and CAGR:
    /// 252 for exchange-traded equities, 365 for crypto, which never closes.
    pub periods_per_year: f64,
    /// Quantity rounding.
    pub lot: LotRule,
    /// Whether a negative target may open a short. When false a negative
    /// target is treated as flat.
    pub allow_short: bool,
}

impl AssetRules {
    /// Equities: 252 bars/year, whole shares, shorting allowed.
    pub const fn equity() -> Self {
        Self { periods_per_year: 252.0, lot: LotRule::Whole, allow_short: true }
    }

    /// Crypto: 365 bars/year, fractional to 1e-8, long-only (spot venues such
    /// as Alpaca do not lend crypto to short).
    pub const fn crypto() -> Self {
        Self {
            periods_per_year: 365.0,
            lot: LotRule::Fractional { increment: 1e-8 },
            allow_short: false,
        }
    }
}

impl Default for AssetRules {
    fn default() -> Self { Self::equity() }
}

/// Positions smaller than this are dust from float arithmetic, not holdings.
const QTY_EPSILON: f64 = 1e-12;

// ─── Execution policy ────────────────────────────────────────────────────────

/// How many shares to transact on each signal.
#[derive(Debug, Serialize, Clone)]
pub enum SizingRule {
    /// Spend all available cash on buys; liquidate everything on sells.
    AllIn,
    /// Trade a fixed number of shares (capped by cash / holdings).
    FixedShares(u32),
    /// Trade a fixed notional dollar amount of shares.
    FixedDollar(f64),
    /// Trade a fixed fraction (0–1) of current portfolio NAV.
    FixedFraction(f64),
}

/// Per-trade costs applied on both sides of every execution.
#[derive(Debug, Serialize, Clone)]
pub struct ExecutionCosts {
    /// Flat fee deducted from cash per trade (buy or sell).
    pub commission_per_trade: f64,
    /// One-way price penalty: buys pay `price × (1 + slippage)`,
    /// sells receive `price × (1 − slippage)`.
    pub slippage_pct: f64,
}

impl Default for ExecutionCosts {
    fn default() -> Self {
        Self { commission_per_trade: 0.0, slippage_pct: 0.0 }
    }
}

// ─── Output types ─────────────────────────────────────────────────────────────

/// A single point on the equity curve: portfolio NAV on a given date.
#[derive(Debug, Serialize, Clone)]
pub struct EquityPoint {
    pub date: NaiveDate,
    /// Net asset value: cash + position × close price.
    pub nav: f64,
}

/// Fraction of NAV held in the asset at a bar's close: `qty × price / NAV`.
/// Positive long, negative short, 0 flat.
#[derive(Debug, Serialize, Clone)]
pub struct ExposurePoint {
    pub date: NaiveDate,
    pub exposure: f64,
}

/// A record of one executed trade.
#[derive(Debug, Serialize, Clone)]
pub struct TradeRecord {
    pub date: NaiveDate,
    pub action: Signal,
    /// Units traded, always positive; `action` gives the direction. Whole for
    /// equities, fractional for crypto.
    pub qty: f64,
    /// Execution price after slippage.
    pub price: f64,
    /// Commission paid for this trade.
    pub commission: f64,
    /// Cash balance immediately after the trade.
    pub cash_after: f64,
    /// Realized P&L for trades that reduce a position:
    /// `(exec_price − avg_cost) × qty × side − commission`, where side is +1 for
    /// closing a long and −1 for covering a short. `None` for trades that open
    /// or add to a position.
    pub pnl: Option<f64>,
}

// ─── Portfolio ────────────────────────────────────────────────────────────────

/// Tracks cash, position, equity curve, exposure and trade log for one symbol.
#[derive(Debug, Clone)]
pub struct Portfolio {
    pub symbol: String,
    pub initial_cash: f64,
    cash: f64,
    /// Signed position: positive long, negative short.
    qty: f64,
    /// Volume-weighted average entry price of the open position's |qty| units
    /// (for realized P&L when it is reduced).
    cost_basis: f64,
    sizing: SizingRule,
    costs: ExecutionCosts,
    rules: AssetRules,
    equity_curve: Vec<EquityPoint>,
    exposure: Vec<ExposurePoint>,
    trades: Vec<TradeRecord>,
}

impl Portfolio {
    pub fn new(initial_cash: f64, symbol: String) -> Self {
        Self {
            symbol,
            initial_cash,
            cash: initial_cash,
            qty: 0.0,
            cost_basis: 0.0,
            sizing: SizingRule::AllIn,
            costs: ExecutionCosts::default(),
            rules: AssetRules::default(),
            equity_curve: Vec::new(),
            exposure: Vec::new(),
            trades: Vec::new(),
        }
    }

    /// Set the asset-class rules (lot rounding, shorting, annualization).
    pub fn with_rules(mut self, rules: AssetRules) -> Self {
        self.rules = rules;
        self
    }

    pub fn rules(&self) -> &AssetRules { &self.rules }

    /// Set the position-sizing rule (builder pattern).
    pub fn with_sizing(mut self, sizing: SizingRule) -> Self {
        self.sizing = sizing;
        self
    }

    /// Set execution costs (builder pattern).
    pub fn with_costs(mut self, costs: ExecutionCosts) -> Self {
        self.costs = costs;
        self
    }

    /// Execute a buy using the configured sizing rule and costs.
    ///
    /// No-op if price ≤ 0, cash is insufficient for even one share after commission,
    /// or the sizing rule resolves to 0 shares.
    pub fn execute_buy(&mut self, price: f64, date: NaiveDate) {
        if price <= 0.0 { return; }
        let exec_price = price * (1.0 + self.costs.slippage_pct);
        let available_cash = self.cash - self.costs.commission_per_trade;
        if available_cash <= 0.0 { return; }

        let lot = self.rules.lot;
        let max_affordable = lot.round(available_cash / exec_price);
        if max_affordable <= 0.0 { return; }

        let shares = match &self.sizing {
            SizingRule::AllIn => max_affordable,
            SizingRule::FixedShares(n) => (*n as f64).min(max_affordable),
            SizingRule::FixedDollar(d) => lot.round(*d / exec_price).min(max_affordable),
            SizingRule::FixedFraction(f) => {
                let target = lot.round(self.nav(price) * f / exec_price);
                target.min(max_affordable)
            }
        };
        if shares <= 0.0 { return; }

        let total_cost = shares * exec_price + self.costs.commission_per_trade;
        self.cash -= total_cost;

        // Update volume-weighted average cost basis
        let prev_value = self.qty * self.cost_basis;
        let new_value = shares * exec_price;
        self.qty += shares;
        self.cost_basis = (prev_value + new_value) / self.qty;

        self.trades.push(TradeRecord {
            date,
            action: Signal::Buy,
            qty: shares,
            price: exec_price,
            commission: self.costs.commission_per_trade,
            cash_after: self.cash,
            pnl: None,
        });
    }

    /// Execute a sell using the configured sizing rule and costs.
    ///
    /// No-op if no shares are held or the sizing rule resolves to 0.
    /// Sell out of a **long** position (all of it, under `AllIn`). A no-op when
    /// flat or short: `Sell` is the built-in strategies' exit, never an entry.
    pub fn execute_sell(&mut self, price: f64, date: NaiveDate) {
        if self.qty <= 0.0 { return; }
        let exec_price = price * (1.0 - self.costs.slippage_pct);
        let lot = self.rules.lot;

        let shares = match &self.sizing {
            SizingRule::AllIn => self.qty,
            SizingRule::FixedShares(n) => (*n as f64).min(self.qty),
            SizingRule::FixedDollar(d) => lot.round((*d) / exec_price).min(self.qty),
            SizingRule::FixedFraction(f) => {
                let target = lot.round(self.nav(price) * f / exec_price);
                target.min(self.qty)
            }
        };
        if shares <= 0.0 { return; }

        let proceeds = shares * exec_price - self.costs.commission_per_trade;
        let pnl = (exec_price - self.cost_basis) * shares - self.costs.commission_per_trade;
        self.cash += proceeds;
        self.qty -= shares;
        if self.qty.abs() < QTY_EPSILON {
            self.qty = 0.0;
            self.cost_basis = 0.0;
        }

        self.trades.push(TradeRecord {
            date,
            action: Signal::Sell,
            qty: shares,
            price: exec_price,
            commission: self.costs.commission_per_trade,
            cash_after: self.cash,
            pnl: Some(pnl),
        });
    }

    /// Move the position to `target` × NAV, a fraction in [-1, 1].
    ///
    /// The general form of Buy/Sell: 1 is fully long, 0 flat, -1 fully short
    /// (if the asset allows it; otherwise a negative target means flat). The
    /// desired quantity is `target × NAV ÷ execution price`, rounded toward
    /// zero by the lot rule, and only the difference from the current position
    /// is traded.
    ///
    /// * **Rebalance band.** Nothing trades unless the move is worth more than
    ///   `band × NAV`. Without it, a constant target re-trades the drift of
    ///   every bar — and pays commission on each.
    /// * **Cash.** A buy never spends more cash than there is, after commission.
    /// * **Crossing zero** (long → short or back) is recorded as two trades —
    ///   a close that realizes PnL, then an open at a fresh cost basis — so the
    ///   trade log's PnL is right. The commission is charged once, on the close.
    /// * **Shorts** credit the sale proceeds to cash; NAV stays
    ///   `cash + qty × price`. No borrow fee or margin interest is modelled, and
    ///   |target| ≤ 1 keeps gross exposure at most 1× NAV.
    // `!(x > 0.0)` rather than `x <= 0.0`: the negation also rejects NaN.
    #[allow(clippy::neg_cmp_op_on_partial_ord)]
    pub fn execute_target(&mut self, target: f64, price: f64, band: f64, date: NaiveDate) {
        if !(price > 0.0) || !target.is_finite() { return; }
        let mut target = target.clamp(-1.0, 1.0);
        if target < 0.0 && !self.rules.allow_short { target = 0.0; }

        let nav = self.nav(price);
        if !(nav > 0.0) { return; }
        let frictionless = target * nav / price;
        if (frictionless - self.qty).abs() * price <= band.max(0.0) * nav {
            return;
        }

        let lot = self.rules.lot;
        let commission = self.costs.commission_per_trade;
        if frictionless > self.qty {
            let exec = price * (1.0 + self.costs.slippage_pct);
            let desired = lot.round(target * nav / exec);
            let affordable = lot.round(((self.cash - commission) / exec).max(0.0));
            let amount = lot.round((desired - self.qty).min(affordable));
            if amount >= lot.min_qty() - QTY_EPSILON {
                self.fill(Signal::Buy, amount, exec, date);
            }
        } else {
            let exec = price * (1.0 - self.costs.slippage_pct);
            let desired = lot.round(target * nav / exec);
            let amount = lot.round(self.qty - desired);
            if amount >= lot.min_qty() - QTY_EPSILON {
                self.fill(Signal::Sell, amount, exec, date);
            }
        }
    }

    /// Apply a signed fill of `amount` (> 0) units at `exec`, splitting a
    /// zero-crossing into a close and an open.
    fn fill(&mut self, action: Signal, amount: f64, exec: f64, date: NaiveDate) {
        let direction = if action == Signal::Buy { 1.0 } else { -1.0 };
        let commission = self.costs.commission_per_trade;

        // The part of the trade that reduces the existing position.
        let closing = if self.qty != 0.0 && self.qty.signum() != direction {
            amount.min(self.qty.abs())
        } else {
            0.0
        };
        let opening = amount - closing;

        if closing > 0.0 {
            let held_sign = self.qty.signum();
            self.cash -= direction * closing * exec + commission;
            let pnl = (exec - self.cost_basis) * closing * held_sign - commission;
            self.qty += direction * closing;
            if self.qty.abs() < QTY_EPSILON {
                self.qty = 0.0;
                self.cost_basis = 0.0;
            }
            self.trades.push(TradeRecord {
                date, action: action.clone(), qty: closing, price: exec,
                commission, cash_after: self.cash, pnl: Some(pnl),
            });
        }

        if opening > QTY_EPSILON {
            // Commission was already paid on the closing leg, if there was one.
            let fee = if closing > 0.0 { 0.0 } else { commission };
            self.cash -= direction * opening * exec + fee;
            let held = self.qty.abs();
            self.cost_basis = (held * self.cost_basis + opening * exec) / (held + opening);
            self.qty += direction * opening;
            self.trades.push(TradeRecord {
                date, action, qty: opening, price: exec,
                commission: fee, cash_after: self.cash, pnl: None,
            });
        }
    }

    /// Append the current NAV (and exposure) to the curves.
    pub fn record_nav(&mut self, price: f64, date: NaiveDate) {
        let nav = self.nav(price);
        self.equity_curve.push(EquityPoint { date, nav });
        let exposure = if nav != 0.0 { self.qty * price / nav } else { 0.0 };
        self.exposure.push(ExposurePoint { date, exposure });
    }

    /// Current net asset value: cash + qty × price (qty negative when short).
    pub fn nav(&self, price: f64) -> f64 {
        self.cash + self.qty * price
    }

    /// Current signed position.
    pub fn qty(&self) -> f64 { self.qty }

    pub fn equity_curve(&self) -> &[EquityPoint] { &self.equity_curve }
    pub fn exposure(&self) -> &[ExposurePoint] { &self.exposure }
    pub fn trades(&self) -> &[TradeRecord] { &self.trades }
    pub fn cash(&self) -> f64 { self.cash }

    /// Consume the portfolio, handing over its recorded series without copying:
    /// `(equity_curve, trades, exposure)`.
    pub fn into_series(self) -> (Vec<EquityPoint>, Vec<TradeRecord>, Vec<ExposurePoint>) {
        (self.equity_curve, self.trades, self.exposure)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::NaiveDate;

    fn date(d: u32) -> NaiveDate {
        NaiveDate::from_ymd_opt(2024, 1, d).unwrap()
    }

    fn portfolio() -> Portfolio {
        Portfolio::new(1000.0, "TEST".to_string())
    }

    #[test]
    fn execute_buy_acquires_max_shares() {
        let mut p = portfolio();
        p.execute_buy(100.0, date(1));
        assert_eq!(p.qty(), 10.0);
        assert!((p.cash() - 0.0).abs() < 1e-9);
        assert_eq!(p.trades().len(), 1);
        assert!(p.trades()[0].pnl.is_none());
    }

    #[test]
    fn execute_sell_liquidates_position_and_records_pnl() {
        let mut p = portfolio();
        p.execute_buy(100.0, date(1));   // 10 shares @ 100, cost_basis = 100
        p.execute_sell(150.0, date(2));  // sell 10 @ 150
        assert_eq!(p.qty(), 0.0);
        assert!((p.cash() - 1500.0).abs() < 1e-9);
        let pnl = p.trades()[1].pnl.unwrap();
        assert!((pnl - 500.0).abs() < 1e-9, "pnl = {pnl}"); // (150-100)*10
    }

    #[test]
    fn commission_is_deducted_on_both_sides() {
        let costs = ExecutionCosts { commission_per_trade: 5.0, slippage_pct: 0.0 };
        let mut p = Portfolio::new(1000.0, "T".to_string()).with_costs(costs);
        p.execute_buy(100.0, date(1));  // pays 5 commission + shares
        // max affordable: (1000 - 5) / 100 = 9 shares, cost = 9*100 + 5 = 905
        assert_eq!(p.qty(), 9.0);
        assert!((p.cash() - 95.0).abs() < 1e-9);
        p.execute_sell(100.0, date(2)); // proceeds = 9*100 - 5 = 895
        assert!((p.cash() - 990.0).abs() < 1e-9);
    }

    #[test]
    fn slippage_worsens_execution_price() {
        let costs = ExecutionCosts { commission_per_trade: 0.0, slippage_pct: 0.01 };
        let mut p = Portfolio::new(1000.0, "T".to_string()).with_costs(costs);
        p.execute_buy(100.0, date(1)); // exec @ 101
        assert_eq!(p.trades()[0].price, 101.0);
        p.execute_sell(100.0, date(2)); // exec @ 99
        assert_eq!(p.trades()[1].price, 99.0);
    }

    #[test]
    fn fixed_shares_sizing_buys_exactly_n() {
        let mut p = Portfolio::new(10_000.0, "T".to_string())
            .with_sizing(SizingRule::FixedShares(3));
        p.execute_buy(100.0, date(1));
        assert_eq!(p.qty(), 3.0);
    }

    #[test]
    fn fixed_dollar_sizing_buys_correct_shares() {
        let mut p = Portfolio::new(10_000.0, "T".to_string())
            .with_sizing(SizingRule::FixedDollar(500.0));
        p.execute_buy(100.0, date(1)); // 500/100 = 5 shares
        assert_eq!(p.qty(), 5.0);
    }

    #[test]
    fn equity_curve_tracks_nav_per_bar() {
        let mut p = portfolio();
        p.execute_buy(100.0, date(1));    // 10 shares, 0 cash
        p.record_nav(100.0, date(1));     // nav = 1000
        p.record_nav(110.0, date(2));     // nav = 1100
        let curve = p.equity_curve();
        assert!((curve[0].nav - 1000.0).abs() < 1e-9);
        assert!((curve[1].nav - 1100.0).abs() < 1e-9);
    }

    #[test]
    fn execute_buy_no_op_when_price_zero() {
        let mut p = portfolio();
        p.execute_buy(0.0, date(1));
        assert_eq!(p.qty(), 0.0);
        assert_eq!(p.trades().len(), 0);
    }

    #[test]
    fn execute_sell_no_op_when_no_shares() {
        let mut p = portfolio();
        p.execute_sell(100.0, date(1));
        assert_eq!(p.trades().len(), 0);
        assert!((p.cash() - 1000.0).abs() < 1e-9);
    }

    #[test]
    fn cost_basis_updates_on_multiple_buys() {
        let mut p = Portfolio::new(2000.0, "T".to_string())
            .with_sizing(SizingRule::FixedShares(5));
        p.execute_buy(100.0, date(1)); // 5 shares @ 100, basis = 100
        p.execute_buy(200.0, date(2)); // 5 more shares @ 200, basis = (500+1000)/10 = 150
        // FixedShares(5) sells 5 shares @ 200: pnl = (200 - 150) * 5 = 250
        p.execute_sell(200.0, date(3));
        let pnl = p.trades().last().unwrap().pnl.unwrap();
        assert!((pnl - 250.0).abs() < 1e-9, "pnl = {pnl}");
    }

    // ─── Target positions, shorts, lots ───────────────────────────────────────

    fn crypto(cash: f64) -> Portfolio {
        Portfolio::new(cash, "BTC".to_string()).with_rules(AssetRules::crypto())
    }

    #[test]
    fn fractional_rounding_is_not_fooled_by_float_representation() {
        // 0.29 / 0.01 == 28.999999999999996: still 29 lots, not 28.
        let f = LotRule::Fractional { increment: 0.01 };
        assert!((f.round(0.29) - 0.29).abs() < 1e-12, "{}", f.round(0.29));
        assert!((f.round(-0.29) + 0.29).abs() < 1e-12);
    }

    #[test]
    fn whole_lot_rounds_toward_zero_both_ways() {
        assert_eq!(LotRule::Whole.round(9.99), 9.0);
        assert_eq!(LotRule::Whole.round(-9.99), -9.0);
        let f = LotRule::Fractional { increment: 0.01 };
        assert!((f.round(1.239) - 1.23).abs() < 1e-12);
        assert!((f.round(-1.239) + 1.23).abs() < 1e-12);
    }

    #[test]
    fn target_one_goes_fully_long_in_whole_shares() {
        let mut p = portfolio(); // 1000 cash
        p.execute_target(1.0, 30.0, 0.0, date(1));
        assert_eq!(p.qty(), 33.0); // 1000/30 = 33.3 → 33
        assert!((p.cash() - 10.0).abs() < 1e-9);
        assert_eq!(p.trades()[0].action, Signal::Buy);
    }

    #[test]
    fn target_half_holds_half_of_nav() {
        let mut p = portfolio();
        p.execute_target(0.5, 10.0, 0.0, date(1));
        assert_eq!(p.qty(), 50.0);
        p.execute_target(0.0, 10.0, 0.0, date(2));
        assert_eq!(p.qty(), 0.0);
        assert!((p.cash() - 1000.0).abs() < 1e-9);
    }

    #[test]
    fn crypto_buys_fractional_units_a_whole_share_rule_could_not() {
        let mut p = crypto(1000.0);
        p.execute_target(1.0, 60_000.0, 0.0, date(1));
        assert!((p.qty() - 1000.0 / 60_000.0).abs() < 1e-8);
        assert!(p.cash() >= 0.0);
        // The whole-share engine would have bought nothing.
        let mut q = Portfolio::new(1000.0, "BTC".to_string());
        q.execute_target(1.0, 60_000.0, 0.0, date(1));
        assert_eq!(q.qty(), 0.0);
    }

    #[test]
    fn negative_target_opens_a_short_and_covering_realizes_pnl() {
        let mut p = portfolio();
        p.execute_target(-1.0, 100.0, 0.0, date(1));
        assert_eq!(p.qty(), -10.0);
        assert!((p.cash() - 2000.0).abs() < 1e-9, "short proceeds credited");
        assert!((p.nav(100.0) - 1000.0).abs() < 1e-9);
        assert!((p.nav(80.0) - 1200.0).abs() < 1e-9, "short gains as price falls");

        p.execute_target(0.0, 80.0, 0.0, date(2));
        assert_eq!(p.qty(), 0.0);
        let pnl = p.trades()[1].pnl.unwrap();
        assert!((pnl - 200.0).abs() < 1e-9, "covering 10 @ 80 after shorting @ 100: {pnl}");
        assert_eq!(p.trades()[1].action, Signal::Buy);
    }

    #[test]
    fn a_long_to_short_flip_is_recorded_as_a_close_and_an_open() {
        let costs = ExecutionCosts { commission_per_trade: 2.0, slippage_pct: 0.0 };
        let mut p = Portfolio::new(1000.0, "T".to_string()).with_costs(costs);
        p.execute_target(1.0, 10.0, 0.0, date(1)); // (1000-2)/10 → 99 sh
        assert_eq!(p.qty(), 99.0);
        p.execute_target(-1.0, 12.0, 0.0, date(2));
        let t = p.trades();
        assert_eq!(t.len(), 3);
        // Close: sell 99 @ 12, pnl (12-10)*99 - 2 commission, charged once.
        assert_eq!(t[1].qty, 99.0);
        assert!((t[1].pnl.unwrap() - (2.0 * 99.0 - 2.0)).abs() < 1e-9);
        assert_eq!(t[1].commission, 2.0);
        // Open: the short leg, fresh basis, no PnL, no second commission.
        assert_eq!(t[2].action, Signal::Sell);
        assert!(t[2].pnl.is_none());
        assert_eq!(t[2].commission, 0.0);
        assert!(p.qty() < 0.0);
        // Short sized off NAV: nav after close = 10 + 99*12 - 2 = 1196 → 99 sh @ 12
        assert_eq!(p.qty(), -99.0);
    }

    #[test]
    fn negative_target_is_flat_when_the_asset_cannot_be_shorted() {
        let mut p = crypto(1000.0);
        p.execute_target(1.0, 100.0, 0.0, date(1));
        p.execute_target(-1.0, 100.0, 0.0, date(2));
        assert!(p.qty().abs() < 1e-12, "closed, not reversed");
        assert_eq!(p.trades().len(), 2);
    }

    #[test]
    fn moves_inside_the_rebalance_band_do_not_trade() {
        let mut p = portfolio();
        p.execute_target(1.0, 10.0, 0.05, date(1)); // 100 sh
        assert_eq!(p.trades().len(), 1);
        // Price drifts; target 1.0 would trade a few shares — under 5 % of NAV.
        p.execute_target(0.97, 10.0, 0.05, date(2));
        assert_eq!(p.trades().len(), 1, "a 3 % move is inside a 5 % band");
        p.execute_target(0.5, 10.0, 0.05, date(3));
        assert_eq!(p.trades().len(), 2);
        assert_eq!(p.qty(), 50.0);
    }

    #[test]
    fn a_buy_never_overdraws_cash_after_costs() {
        let costs = ExecutionCosts { commission_per_trade: 5.0, slippage_pct: 0.01 };
        let mut p = Portfolio::new(1000.0, "T".to_string()).with_costs(costs);
        p.execute_target(1.0, 10.0, 0.0, date(1));
        assert!(p.cash() >= 0.0, "cash {}", p.cash());
    }

    #[test]
    fn out_of_range_and_non_finite_targets_are_clamped_or_ignored() {
        let mut p = portfolio();
        p.execute_target(f64::NAN, 10.0, 0.0, date(1));
        assert!(p.trades().is_empty());
        p.execute_target(5.0, 10.0, 0.0, date(1)); // clamped to 1.0
        assert_eq!(p.qty(), 100.0);
    }

    #[test]
    fn exposure_tracks_signed_fraction_of_nav() {
        let mut p = portfolio();
        p.execute_target(-0.5, 10.0, 0.0, date(1));
        p.record_nav(10.0, date(1));
        assert!((p.exposure()[0].exposure + 0.5).abs() < 1e-9);
    }
}
