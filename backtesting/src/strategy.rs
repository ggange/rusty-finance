pub mod rsi;
pub mod ma;
pub mod macd;
pub mod bollinger_bands;

use serde::Serialize;
use crate::data::Candle;

/// Trait that a trading strategy must implement.
///
/// `on_bar` is called once per candle in chronological order. Strategies are stateful and
/// accumulate internal history (e.g. moving average windows) across calls.
pub trait Strategy {
    /// Evaluate the current bar and return a trading signal.
    fn on_bar(&mut self, candle: &Candle) -> Signal;

    /// Smallest move, as a fraction of NAV, worth trading toward a
    /// [`Signal::Target`]. Below it the position is left alone, so a strategy
    /// that holds a constant target does not re-trade every bar's drift. Only
    /// consulted for `Target` signals; Buy/Sell ignore it.
    fn rebalance_band(&self) -> f64 { 0.0 }
}

/// Let a boxed trait object satisfy [`Strategy`] itself, so heterogeneous
/// strategies (e.g. an MA crossover and an RSI) can be stored together as
/// `Box<dyn Strategy>` and still drive a generic [`crate::engine::BacktestEngine`].
impl Strategy for Box<dyn Strategy> {
    fn on_bar(&mut self, candle: &Candle) -> Signal {
        (**self).on_bar(candle)
    }

    fn rebalance_band(&self) -> f64 {
        (**self).rebalance_band()
    }
}

/// Arithmetic mean of a window, summed left to right in the order given.
///
/// The one averaging helper the built-in strategies share. Summation order is
/// part of the result's bits, and the snapshot test pins those, so callers pass
/// their window oldest first, exactly as they hold it.
pub(crate) fn mean(values: impl ExactSizeIterator<Item = f64>) -> f64 {
    let n = values.len();
    values.sum::<f64>() / n as f64
}

/// The action a strategy recommends for the current bar.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub enum Signal {
    /// Enter a long position (buy as many shares as cash allows).
    Buy,
    /// Exit the long position (sell all shares held).
    Sell,
    /// Take no action this bar.
    Hold,
    /// Hold this fraction of NAV in the asset: 1.0 fully long, 0.0 flat, -1.0
    /// fully short (where the asset allows shorting). The general form of
    /// Buy/Sell, for strategies that size, scale in and out, or go short.
    ///
    /// Values must be finite and within [-1, 1]; the engine clamps, and the
    /// Python bindings reject anything else before it gets here.
    Target(f64),
}

