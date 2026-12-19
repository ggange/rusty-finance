"""One registry for every strategy: the Rust built-ins and Python plugin files.

Python strategies live in `strategies/` at the repo root, or wherever
RUSTY_FINANCE_STRATEGIES_DIR points:

    strategies/mine.py              → "py:mine"
    strategies/examples/donchian.py → "py:examples.donchian"

Files starting with "_" (the template) are skipped. Each file defines one
`Strategy` subclass; with several, each gets "py:<file>.<Class>".

A file is re-imported when its mtime changes, so editing a strategy and
clicking Run uses the new code with no restart. A file that fails to import,
or defines no strategy, is listed with its traceback in `error` and doesn't
take anything else down.

The Rust engine builds Python strategies by calling back into this module
(`_resolve`, registered with the bindings on import). Every build gets a fresh
instance, so a strategy's state never leaks between sweep cells or
walk-forward folds.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import os
import sys
import threading
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

from api.sdk.base import Strategy

PREFIX = "py:"
_REPO_ROOT = Path(__file__).resolve().parents[1]

# ─── Built-ins (implemented in Rust) ──────────────────────────────────────────

BUILTINS: list[dict] = [
    {
        "type": "ma_ema",
        "name": "EMA Crossover",
        "description": "Buy when short EMA crosses above long EMA; sell on cross below.",
        "params": [
            {"name": "short_window", "type": "integer", "default": 5,  "min": 1, "description": "Short EMA period (bars)"},
            {"name": "long_window",  "type": "integer", "default": 20, "min": 2, "description": "Long EMA period (bars)"},
        ],
    },
    {
        "type": "ma_sma",
        "name": "SMA Crossover",
        "description": "Buy when short SMA crosses above long SMA; sell on cross below.",
        "params": [
            {"name": "short_window", "type": "integer", "default": 5,  "min": 1},
            {"name": "long_window",  "type": "integer", "default": 20, "min": 2},
        ],
    },
    {
        "type": "ma_wma",
        "name": "WMA Crossover",
        "description": "Buy when short WMA crosses above long WMA; sell on cross below.",
        "params": [
            {"name": "short_window", "type": "integer", "default": 5,  "min": 1},
            {"name": "long_window",  "type": "integer", "default": 20, "min": 2},
        ],
    },
    {
        "type": "rsi",
        "name": "RSI",
        "description": "Buy when RSI < 30 (oversold); sell when RSI > 70 (overbought).",
        "params": [
            {"name": "period", "type": "integer", "default": 14, "min": 2, "description": "Look-back period (bars)"},
        ],
    },
    {
        "type": "macd",
        "name": "MACD",
        "description": "Buy when MACD line crosses above signal line; sell on cross below.",
        "params": [
            {"name": "fast_period",   "type": "integer", "default": 12, "min": 2, "description": "Fast EMA period (bars)"},
            {"name": "slow_period",   "type": "integer", "default": 26, "min": 3, "description": "Slow EMA period (bars)"},
            {"name": "signal_period", "type": "integer", "default": 9,  "min": 2, "description": "Signal line period (bars)"},
        ],
    },
    {
        "type": "bollinger_bands",
        "name": "Bollinger Bands",
        "description": "Buy when price closes below lower band; sell when it closes above upper band.",
        "params": [
            {"name": "period",       "type": "integer", "default": 20,  "min": 2,   "description": "Lookback period (bars)"},
            {"name": "std_dev_mult", "type": "number",  "default": 2.0, "min": 0.5, "step": 0.5, "description": "Band width (σ)"},
        ],
    },
]
for _b in BUILTINS:
    _b.update(source="builtin", asset_classes=["crypto", "equity"], allow_short=False, error=None)


def is_python_key(key: str) -> bool:
    return isinstance(key, str) and key.startswith(PREFIX)


class UnknownStrategy(KeyError):
    pass


class BrokenStrategy(RuntimeError):
    """The strategy's file failed to load; the message carries the traceback."""


# ─── Python plugin registry ───────────────────────────────────────────────────


@dataclass
class _Entry:
    key: str
    path: Optional[Path]
    cls: Optional[type[Strategy]] = None
    error: Optional[str] = None

    def meta(self) -> dict:
        if self.cls is None:
            return {
                "type": self.key, "name": self.key, "description": "", "params": [],
                "source": "python", "asset_classes": [], "allow_short": False,
                "error": self.error, "file": _rel(self.path),
            }
        c = self.cls
        return {
            "type": self.key,
            "name": c.display_name(),
            "description": c.description or (inspect.getdoc(c) or "").split("\n")[0],
            "params": [spec.to_meta(name) for name, spec in c.params.items()],
            "source": "python",
            "asset_classes": sorted(c.asset_classes),
            "allow_short": bool(c.allow_short),
            "error": None,
            "file": _rel(self.path),
        }


def _rel(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return str(path.relative_to(_REPO_ROOT))
    except ValueError:
        return str(path)


@dataclass
class Registry:
    """Python strategies found under `root`, plus any registered directly."""

    root: Path
    _files: dict[Path, tuple[float, list[_Entry]]] = field(default_factory=dict)
    _adhoc: dict[str, _Entry] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    # ── Scanning ─────────────────────────────────────────────────────────

    def _candidates(self) -> list[tuple[Path, str]]:
        out = []
        for sub, prefix in ((self.root, ""), (self.root / "examples", "examples.")):
            if not sub.is_dir():
                continue
            for p in sorted(sub.glob("*.py")):
                if not p.name.startswith("_"):
                    out.append((p, prefix + p.stem))
        return out

    def refresh(self, force: bool = False) -> None:
        """Re-import files that changed (or all of them, with `force`)."""
        with self._lock:
            seen = set()
            for path, stem in self._candidates():
                seen.add(path)
                try:
                    mtime = path.stat().st_mtime_ns
                except FileNotFoundError:
                    continue
                cached = self._files.get(path)
                if not force and cached and cached[0] == mtime:
                    continue
                self._files[path] = (mtime, _load_file(path, stem))
            for gone in set(self._files) - seen:
                del self._files[gone]

    def entries(self) -> list[_Entry]:
        with self._lock:
            out = [e for _, es in self._files.values() for e in es]
            out.extend(self._adhoc.values())
        return sorted(out, key=lambda e: e.key)

    # ── Lookup ───────────────────────────────────────────────────────────

    def get(self, key: str) -> type[Strategy]:
        """The class for `key`. Uses what's loaded; call `refresh` to pick up edits."""
        with self._lock:
            entry = self._adhoc.get(key) or next(
                (e for _, es in self._files.values() for e in es if e.key == key), None
            )
        if entry is None:
            raise UnknownStrategy(f"unknown strategy {key!r}")
        if entry.cls is None:
            raise BrokenStrategy(f"{key} failed to load:\n{entry.error}")
        return entry.cls

    def register(self, cls: type[Strategy], key: Optional[str] = None) -> str:
        """Register a class that doesn't live in the strategies folder.

        Used by the notebook helpers: `backtest(MyStrategy, ...)` registers
        `MyStrategy` under "py:adhoc.MyStrategy" for the duration of the process.
        """
        if not (inspect.isclass(cls) and issubclass(cls, Strategy)):
            raise TypeError(f"{cls!r} is not a Strategy subclass")
        key = key or f"{PREFIX}adhoc.{cls.__qualname__}"
        with self._lock:
            self._adhoc[key] = _Entry(key=key, path=None, cls=cls)
        return key


def _load_file(path: Path, stem: str) -> list[_Entry]:
    key = PREFIX + stem
    # A unique module name per content, so a reload never hands back the old
    # module from sys.modules.
    digest = hashlib.sha1(path.read_bytes()).hexdigest()[:10]
    mod_name = f"rf_strategies.{stem}_{digest}"
    try:
        spec = importlib.util.spec_from_file_location(mod_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        # Compiled here from the source, not through the loader: the loader's
        # __pycache__ is keyed on mtime-in-seconds plus size, so an edit within
        # the same second that keeps the size (1.0 → 0.5) would load stale code.
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    except BaseException:  # noqa: BLE001 — a user's file can raise anything, even SystemExit
        sys.modules.pop(mod_name, None)
        return [_Entry(key=key, path=path, error=traceback.format_exc(limit=-8))]

    classes = [
        obj for obj in vars(module).values()
        if inspect.isclass(obj) and issubclass(obj, Strategy) and obj is not Strategy
        and obj.__module__ == mod_name and not inspect.isabstract(obj)
    ]
    if not classes:
        return [_Entry(key=key, path=path, error=f"{path.name} defines no Strategy subclass")]
    if len(classes) == 1:
        return [_Entry(key=key, path=path, cls=classes[0])]
    return [_Entry(key=f"{key}.{c.__name__}", path=path, cls=c) for c in classes]


# ─── The process-wide registry ────────────────────────────────────────────────


def default_root() -> Path:
    env = os.environ.get("RUSTY_FINANCE_STRATEGIES_DIR")
    return Path(env).expanduser().resolve() if env else _REPO_ROOT / "strategies"


_registry: Optional[Registry] = None
_registry_lock = threading.Lock()


def get_registry() -> Registry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = Registry(default_root())
            _registry.refresh()
        return _registry


@contextmanager
def use_registry(reg: Registry) -> Iterator[Registry]:
    """Swap the process registry for the duration of a block (tests)."""
    global _registry
    with _registry_lock:
        prev, _registry = _registry, reg
    try:
        reg.refresh()
        yield reg
    finally:
        with _registry_lock:
            _registry = prev


def list_strategies(reload: bool = False) -> list[dict]:
    """Every strategy's metadata, built-ins first. Picks up edited files."""
    reg = get_registry()
    reg.refresh(force=reload)
    return [dict(b) for b in BUILTINS] + [e.meta() for e in reg.entries()]


def validate_params(key: str, params: dict) -> dict:
    """Coerce and validate a Python strategy's params; raise ValueError.

    Refreshes first, so validation always sees the file as it is on disk.
    """
    reg = get_registry()
    reg.refresh()
    try:
        cls = reg.get(key)
    except (UnknownStrategy, BrokenStrategy) as e:
        raise ValueError(str(e).strip("'\"")) from None
    return cls.validate_params(params)


def strategy_class(key: str) -> type[Strategy]:
    return get_registry().get(key)


def _resolve(key: str, params_json: str) -> Strategy:
    """Called by the Rust bridge for every Python strategy it builds."""
    cls = get_registry().get(key)
    return cls(**json.loads(params_json))


try:  # pragma: no cover - exercised whenever the bindings are installed
    import backtesting_py as _bt

    _bt.set_strategy_resolver(_resolve)
except ImportError:
    pass
