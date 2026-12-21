"""What each dataset is: its symbol, asset class and venue symbol.

`data/datasets/_assets.json` maps dataset file names to entries:

    {"BTC-USD.csv": {"symbol": "BTC-USD", "asset_class": "crypto", "venue_symbol": "BTC/USD"}}

A dataset with no entry is guessed from its file name: "<BASE>-USD.csv" (the
yfinance crypto naming) is crypto traded as "<BASE>/USD", and anything else is
an equity whose symbol is the upper-cased file stem. The Alpaca data provider
writes entries as it fetches, so the guess only matters for files added by hand.

The asset class decides the engine rules (`rules()`), which have to match the
Rust engine's `AssetRules` so live sizing and backtests round the same way.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from api.datasets import _data_dir

REGISTRY_FILE = "_assets.json"
_CRYPTO_NAME = re.compile(r"^([A-Z0-9]{2,10})-(USD|USDT|USDC)$")


@dataclass(frozen=True)
class ClassRules:
    periods_per_year: int
    lot_increment: float
    allow_short: bool


# Mirrors `AssetRules::equity()` and `AssetRules::crypto()` in the Rust core.
# Crypto is long-only because Alpaca doesn't allow shorting it.
CLASS_RULES = {
    "equity": ClassRules(periods_per_year=252, lot_increment=1.0, allow_short=True),
    "crypto": ClassRules(periods_per_year=365, lot_increment=1e-8, allow_short=False),
}


@dataclass(frozen=True)
class Asset:
    dataset: str
    symbol: str
    asset_class: str
    venue_symbol: str

    @property
    def rules(self) -> ClassRules:
        return CLASS_RULES[self.asset_class]


def rules(asset_class: str) -> ClassRules:
    try:
        return CLASS_RULES[asset_class]
    except KeyError:
        raise ValueError(
            f"unknown asset_class {asset_class!r}; expected one of {sorted(CLASS_RULES)}"
        ) from None


def round_lot(qty: float, increment: float) -> float:
    """Round toward zero to a whole number of `increment`s.

    Same rule as the engine's `LotRule::round`: a count within float noise of
    a whole number snaps to it (0.29 / 0.01 is 28.999…96, which is 29 lots),
    and anything else truncates, so a buy never rounds up past what it can pay for.
    """
    if increment == 1.0:
        return float(math.trunc(qty))
    lots = qty / increment
    nearest = round(lots)
    if abs(lots - nearest) <= 1e-9 * max(abs(nearest), 1.0):
        return nearest * increment
    return math.trunc(lots) * increment


# ─── Registry file ────────────────────────────────────────────────────────────

_lock = threading.Lock()
_cache: dict[Path, tuple[int, dict]] = {}


def _path() -> Path:
    return _data_dir() / REGISTRY_FILE


def _load() -> dict:
    path = _path()
    try:
        mtime = path.stat().st_mtime_ns
    except FileNotFoundError:
        return {}
    with _lock:
        cached = _cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        data = json.loads(path.read_text())
        _cache[path] = (mtime, data)
        return data


def _guess(dataset: str) -> Asset:
    stem = Path(dataset).stem.upper()
    m = _CRYPTO_NAME.match(stem)
    if m:
        return Asset(dataset, stem, "crypto", f"{m.group(1)}/{m.group(2)}")
    return Asset(dataset, stem, "equity", stem)


def asset_for(dataset: str) -> Asset:
    """The asset a dataset file holds."""
    entry = _load().get(dataset)
    if entry is None:
        return _guess(dataset)
    rules(entry["asset_class"])  # a hand-edited typo should fail loudly
    return Asset(
        dataset=dataset,
        symbol=entry["symbol"],
        asset_class=entry["asset_class"],
        venue_symbol=entry.get("venue_symbol", entry["symbol"]),
    )


def dataset_for(venue_symbol: str) -> str:
    """The dataset file holding `venue_symbol`'s history: `asset_for` reversed.

    Orders and positions are keyed by the venue's symbol ("BTC/USD"); the bars
    live in a dataset ("BTC-USD.csv"). A registered entry wins; otherwise the
    venue's slash becomes the dataset's dash, the inverse of `_guess`.
    """
    for dataset, entry in _load().items():
        if entry.get("venue_symbol", entry.get("symbol")) == venue_symbol:
            return dataset
    return f"{venue_symbol.replace('/', '-')}.csv"


def register(dataset: str, *, symbol: str, asset_class: str, venue_symbol: str) -> Asset:
    """Record what `dataset` is. Written atomically."""
    rules(asset_class)  # validates
    asset = Asset(dataset, symbol, asset_class, venue_symbol)
    path = _path()
    with _lock:
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
        entry = asdict(asset)
        entry.pop("dataset")
        if data.get(dataset) == entry:
            return asset
        data[dataset] = entry
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
        _cache.pop(path, None)
    return asset
