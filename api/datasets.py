import csv
import json
import os
import threading
from pathlib import Path

from fastapi import HTTPException


def _data_dir() -> Path:
    """Directory holding one CSV per symbol. Override with RUSTY_FINANCE_DATA_DIR."""
    env = os.environ.get("RUSTY_FINANCE_DATA_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "data" / "datasets"


def _read_csv_candles(path: Path) -> list[dict]:
    """Parse a CSV into candle dicts, tolerating both upper- and lowercase headers."""
    def pick(row: dict, *keys: str):
        for k in keys:
            if row.get(k) not in (None, ""):
                return row[k]
        return None

    with path.open(newline="") as f:
        out = []
        for row in csv.DictReader(f):
            vol = pick(row, "Volume", "volume")
            out.append({
                "date": pick(row, "Date", "date"),
                "open": float(pick(row, "Open", "open")),
                "high": float(pick(row, "High", "high")),
                "low": float(pick(row, "Low", "low")),
                "close": float(pick(row, "Close", "close")),
                "volume": int(float(vol)) if vol is not None else 0,
            })
        return out


# Catalog metadata per file, keyed by path and valid while (mtime, size) hold.
# Listing used to parse every CSV in full on every call for three facts about
# it. Writers replace files atomically (`marketdata.write_csv`), so a rewrite
# always changes the stat. A file that failed to parse is cached as None, until
# it changes too.
_catalog_cache: dict[Path, tuple[tuple[int, int], dict | None]] = {}
_catalog_lock = threading.Lock()  # the route is sync: FastAPI runs it in threads


def _catalog_entry(path: Path) -> dict | None:
    """Metadata for one CSV, or None if it is unreadable or empty."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    with _catalog_lock:
        cached = _catalog_cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        candles = _read_csv_candles(path)
    except Exception:
        candles = []
    entry = {
        "name": path.name,
        "symbol": path.stem,
        "rows": len(candles),
        "start": candles[0]["date"],
        "end": candles[-1]["date"],
    } if candles else None
    with _catalog_lock:
        _catalog_cache[path] = (stamp, entry)
    return entry


def list_datasets() -> list[dict]:
    """Enumerate available CSV datasets with light metadata. Missing dir → [].

    Each CSV is parsed only when it changed since the last listing."""
    data_dir = _data_dir()
    if not data_dir.is_dir():
        return []
    entries = (_catalog_entry(path) for path in sorted(data_dir.glob("*.csv")))
    return [dict(e) for e in entries if e is not None]  # copies: callers can't edit the cache


def load_dataset(name: str) -> list[dict]:
    """Load a named dataset's candles, guarding against path traversal."""
    safe = os.path.basename(name)
    if safe != name or not safe:
        raise HTTPException(status_code=422, detail=f"invalid dataset name: {name!r}")
    path = _data_dir() / safe
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"dataset not found: {name!r}")
    return _read_csv_candles(path)


def candles_to_json(candles: list[dict]) -> str:
    return json.dumps(candles)
