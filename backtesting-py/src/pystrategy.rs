//! Strategies written in Python, driven bar-by-bar by the Rust engine.
//!
//! A user strategy is a Python class (see `api/sdk`). The engine never learns
//! that: [`PyStrategy`] implements the core [`Strategy`] trait by calling the
//! Python object's `_on_bar` once per candle, so backtest, sweep, walk-forward,
//! portfolio and `latest_signal` all run Python strategies through exactly the
//! code paths the built-ins use — bootstrap intervals and the deflated Sharpe
//! included. The core crate stays pure compute: this bridge lives here, in the
//! bindings.
//!
//! **No look-ahead, by construction.** The engine hands over one bar at a time,
//! in order; a strategy only ever sees the past.
//!
//! **Finding the class.** Rust can't import a user's file, so Python registers a
//! resolver with [`set_strategy_resolver`]: `resolver(key, params_json)` returns
//! a fresh strategy instance. A spec whose `type` starts with `py:` goes through
//! it; everything else is a built-in.
//!
//! **The GIL.** Callers run the engine inside `py.detach`, and each bar
//! re-attaches only for its Python call. Between bars the GIL is free, so a long
//! Python-strategy sweep doesn't freeze the API server.
//!
//! **Errors.** A Rust trait method can't return a Python exception, so the first
//! one raised is parked in the call's shared [`Ctx`]. From then on every
//! `PyStrategy` in that call returns `Hold` without calling Python, the run
//! winds down, and [`Ctx::check`] re-raises it as `StrategyError`, chained to the
//! original exception so the user's traceback survives. A strategy that fails
//! never silently becomes a strategy that holds.

use std::cell::RefCell;
use std::rc::Rc;
use std::sync::Mutex;

use backtesting::data::Candle;
use backtesting::strategy::{Signal, Strategy};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::Value;

pyo3::create_exception!(
    backtesting_py,
    StrategyError,
    pyo3::exceptions::PyException,
    "A user strategy raised, or returned something that isn't a target."
);

/// Prefix marking a spec's `type` as a Python strategy key.
pub const PY_PREFIX: &str = "py:";

static RESOLVER: Mutex<Option<Py<PyAny>>> = Mutex::new(None);

/// Register `resolver(key: str, params_json: str) -> strategy instance`.
///
/// Called once by `api.strategy_registry` on import. Replacing it is allowed
/// (tests, reloads).
#[pyfunction]
pub fn set_strategy_resolver(resolver: Py<PyAny>) {
    *RESOLVER.lock().expect("resolver lock poisoned") = Some(resolver);
}

/// Whether a spec names a Python strategy.
pub fn is_python_spec(spec: &Value) -> bool {
    spec.get("type").and_then(Value::as_str).is_some_and(|t| t.starts_with(PY_PREFIX))
}

/// Per-call state shared by every Python strategy the call builds.
pub struct Ctx {
    error: Rc<RefCell<Option<PyErr>>>,
    /// With `keeping()`, every Python strategy built, in build order, so plot
    /// series can be collected after the engine that owned them is gone. Off
    /// for sweeps and walk-forward, which build hundreds and need none.
    kept: Option<RefCell<Vec<Py<PyAny>>>>,
}

impl Ctx {
    pub fn new() -> Self {
        Self { error: Rc::new(RefCell::new(None)), kept: None }
    }

    /// A context that remembers each Python strategy it builds (`run`, portfolio).
    pub fn keeping() -> Self {
        Self { kept: Some(RefCell::new(Vec::new())), ..Self::new() }
    }

    /// How many Python strategies this context has kept so far.
    pub fn kept_len(&self) -> usize {
        self.kept.as_ref().map_or(0, |k| k.borrow().len())
    }

    /// Build a fresh Python strategy from a `py:` spec. The rest of the spec
    /// (everything but `type`) is passed to the resolver as its parameters.
    pub fn build_python(&self, spec: &Value) -> PyResult<Box<dyn Strategy>> {
        let key = spec["type"].as_str().unwrap_or_default().to_string();
        let mut params = spec.as_object().cloned().unwrap_or_default();
        params.remove("type");
        let params_json = Value::Object(params).to_string();

        Python::attach(|py| {
            let resolver = RESOLVER
                .lock()
                .expect("resolver lock poisoned")
                .as_ref()
                .map(|r| r.clone_ref(py))
                .ok_or_else(|| {
                    PyValueError::new_err(format!(
                        "no Python strategy resolver registered, so {key:?} can't be built — \
                         import api.strategy_registry first"
                    ))
                })?;
            let obj = resolver.bind(py).call1((key.as_str(), params_json))?;
            // No attribute means no band. One that is set must be a usable
            // fraction: silently treating "0.05" or NaN as 0 would turn the
            // band off without a word.
            let band = match obj.getattr_opt("rebalance_band")? {
                None => 0.0,
                Some(b) => match b.extract::<f64>() {
                    Ok(v) if v.is_finite() && v >= 0.0 => v,
                    _ => {
                        return Err(StrategyError::new_err(format!(
                            "{key}: rebalance_band must be a fraction >= 0, got {}",
                            b.repr().map(|r| r.to_string()).unwrap_or_else(|_| "?".into())
                        )));
                    }
                },
            };
            let obj = obj.unbind();
            if let Some(kept) = &self.kept {
                kept.borrow_mut().push(obj.clone_ref(py));
            }
            Ok(Box::new(PyStrategy { key, obj, band, error: Rc::clone(&self.error) })
                as Box<dyn Strategy>)
        })
    }

    /// Re-raise the first exception any Python strategy hit, as StrategyError.
    pub fn check(&self) -> PyResult<()> {
        match self.error.borrow_mut().take() {
            None => Ok(()),
            Some(err) => Python::attach(|py| {
                let wrapped = StrategyError::new_err(err.value(py).to_string());
                wrapped.set_cause(py, Some(err));
                Err(wrapped)
            }),
        }
    }

    /// The `plot(...)` series of the `i`-th kept Python strategy, as JSON.
    pub fn plots(&self, i: usize) -> PyResult<Option<Value>> {
        let Some(obj) = self.kept.as_ref().and_then(|k| k.borrow().get(i).map(|o| {
            Python::attach(|py| o.clone_ref(py))
        })) else {
            return Ok(None);
        };
        Python::attach(|py| {
            let raw: String = obj.bind(py).call_method0("_plots_json")?.extract()?;
            serde_json::from_str(&raw)
                .map(Some)
                .map_err(|e| PyValueError::new_err(format!("bad plot payload: {e}")))
        })
    }
}

/// A Python strategy instance behind the core `Strategy` trait.
struct PyStrategy {
    key: String,
    obj: Py<PyAny>,
    band: f64,
    error: Rc<RefCell<Option<PyErr>>>,
}

impl PyStrategy {
    fn fail(&self, err: PyErr) -> Signal {
        let mut slot = self.error.borrow_mut();
        if slot.is_none() {
            *slot = Some(err);
        }
        Signal::Hold
    }
}

impl Strategy for PyStrategy {
    fn on_bar(&mut self, c: &Candle) -> Signal {
        if self.error.borrow().is_some() {
            return Signal::Hold; // the call is already failing; stop calling Python
        }
        Python::attach(|py| {
            let out = self.obj.bind(py).call_method1(
                "_on_bar",
                (c.date.to_string(), c.open, c.high, c.low, c.close, c.volume),
            );
            let value = match out {
                Ok(v) => v,
                Err(e) => return self.fail(e),
            };
            if value.is_none() {
                return Signal::Hold;
            }
            match value.extract::<f64>() {
                Ok(t) if t.is_finite() && (-1.0..=1.0).contains(&t) => Signal::Target(t),
                Ok(t) => self.fail(PyValueError::new_err(format!(
                    "{} returned target {t} on {}; targets must be finite and within [-1, 1]",
                    self.key, c.date
                ))),
                Err(_) => self.fail(PyValueError::new_err(format!(
                    "{} returned {} on {}; next() must return a float in [-1, 1] or None",
                    self.key,
                    value.get_type().name().map(|n| n.to_string()).unwrap_or_default(),
                    c.date
                ))),
            }
        })
    }

    fn rebalance_band(&self) -> f64 {
        self.band
    }
}
