"""Daily OHLCV refresh: providers in, one CSV per symbol out.

The scheduler and `scripts/fetch_data.py` both go through here. A *provider*
answers one question — "daily bars for this symbol between these dates" — and
everything else (merging, de-duplication, detecting stale history) is shared,
so switching provider is one environment variable:

    RUSTY_FINANCE_DATA_PROVIDER=yfinance   (default)
    RUSTY_FINANCE_DATA_PROVIDER=alpaca

**Adjusted history moves.** Both providers return split- and dividend-adjusted
prices, and adjustment is retroactive: after a 10:1 split every past bar is
re-expressed in post-split units. Appending fresh bars to history stored in the
*old* units produces a seam — a fake 90 % crash that a strategy will happily
sell into. So an incremental refresh re-fetches the last stored bar, compares it
with what is on disk, and if they disagree by more than `SEAM_TOLERANCE` it
discards the stored history and fetches the whole range again. The same check
catches dividends (a small re-adjustment) and a change of provider (whose
adjustment methodology differs slightly).

This module needs only the standard library; a provider's own dependencies are
imported when that provider is used.
"""

from __future__ import annotations

import csv
import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_START = "2020-01-01"

NEW_YORK = ZoneInfo("America/New_York")
#: When an equity day's bar is final: the regular-session close in New York.
EQUITY_CLOSE = time(16, 0)

#: Relative difference in the overlapping bar's close beyond which stored
#: history is treated as differently adjusted and refetched in full. Large
#: enough to ignore float noise, small enough to catch a quarterly dividend.
SEAM_TOLERANCE = 1e-3

CSV_FIELDS = ["Date", "Open", "High", "Low", "Close", "Volume"]


class Provider(Protocol):
    """A source of daily bars. Implementations must return adjusted prices."""

    name: str

    def fetch_daily(self, symbol: str, start: str, end: str | None = None) -> list[dict]:
        """Bars dated `start`..`end` inclusive (end None = latest available),
        as dicts with keys date (YYYY-MM-DD), open, high, low, close, volume,
        sorted ascending. An empty list means no bars, not an error; network
        and API failures raise."""


# ─── CSV I/O ──────────────────────────────────────────────────────────────────

def parse_csv(path: Path) -> list[dict]:
    """Every bar of a dataset CSV, strictly: the one parser for stored bars.

    Headers may be capitalised (`Date`) or not (`date`); `Volume` is optional
    and defaults to 0. A row missing a field, or holding something that isn't a
    number, raises ValueError naming the file and line, so a broken file is
    an error rather than a silently shorter history.
    """
    def field(row: dict, name: str, line: int) -> str:
        for key in (name, name.lower()):
            value = row.get(key)
            if value not in (None, ""):
                return value
        raise ValueError(f"{path.name} line {line}: missing {name}")

    def number(row: dict, name: str, line: int) -> float:
        raw = field(row, name, line)
        try:
            return float(raw)
        except ValueError:
            raise ValueError(f"{path.name} line {line}: {name} {raw!r} is not a number") from None

    bars = []
    with path.open(newline="") as f:
        for line, row in enumerate(csv.DictReader(f), start=2):  # line 1 is the header
            volume = row.get("Volume") or row.get("volume")
            bars.append({
                "date": str(field(row, "Date", line)),
                "open": number(row, "Open", line),
                "high": number(row, "High", line),
                "low": number(row, "Low", line),
                "close": number(row, "Close", line),
                "volume": int(float(volume)) if volume else 0,
            })
    return bars


def read_csv(path: Path) -> list[dict]:
    """Stored bars, or [] if the file is missing, empty or unreadable.

    The lenient front of `parse_csv`, for callers that treat a broken file
    like a missing one (the refresh refetches; the soak skips its samples).
    """
    if not path.is_file():
        return []
    try:
        return parse_csv(path)
    except (ValueError, csv.Error):
        return []


def write_csv(path: Path, bars: list[dict]) -> None:
    """Write bars atomically: a crash mid-write must not truncate history."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_FIELDS)
        for b in bars:
            w.writerow([b["date"], b["open"], b["high"], b["low"], b["close"], int(b["volume"])])
    tmp.replace(path)


def merge_bars(old: list[dict], new: list[dict]) -> list[dict]:
    """Merge on date with the *new* bar winning, sorted ascending.

    New wins so a re-fetched trailing bar picks up the provider's post-close
    revisions rather than keeping a stale copy.
    """
    by_date = {b["date"]: b for b in old}
    by_date.update({b["date"]: b for b in new})
    return [by_date[d] for d in sorted(by_date)]


def settled(bars: list[dict], asset_class: str, now: datetime) -> list[dict]:
    """`bars` without the one whose session is still trading.

    Providers serve the current day's bar while it is forming. Stored, a
    strategy decides on it as if it were a daily close, and once the day
    settles the stored copy no longer matches, so `history_is_stale` throws the
    whole history away. Crypto days are UTC days that end at midnight; an
    equity day ends at the New York close (early closes end sooner, so this
    errs on the safe side).
    """
    if asset_class == "crypto":
        today = now.astimezone(timezone.utc).date()
        return [b for b in bars if b["date"] < today.isoformat()]
    ny = now.astimezone(NEW_YORK)
    if ny.time() >= EQUITY_CLOSE:
        return [b for b in bars if b["date"] <= ny.date().isoformat()]
    return [b for b in bars if b["date"] < ny.date().isoformat()]


def _asset_class(symbol: str) -> str:
    # Imported here so this module stays standard-library-only at import time.
    from api.assets import asset_for

    return asset_for(f"{symbol}.csv").asset_class


def history_is_stale(stored_last: dict, fresh: list[dict]) -> bool:
    """Whether `fresh` re-expresses `stored_last` at a different price level.

    True when the overlapping bar's close moved beyond `SEAM_TOLERANCE`, and
    also when the provider returned newer bars but *not* the overlapping one —
    continuity can't be verified, so it isn't assumed.
    """
    overlap = next((b for b in fresh if b["date"] == stored_last["date"]), None)
    if overlap is None:
        return any(b["date"] > stored_last["date"] for b in fresh)
    old = stored_last["close"]
    if old == 0:
        return overlap["close"] != 0
    return abs(overlap["close"] - old) / abs(old) > SEAM_TOLERANCE


# ─── Refresh ──────────────────────────────────────────────────────────────────

def fetch_incremental(
    symbol: str, out_dir: Path, provider: Provider | None = None, end: str | None = None,
    *, asset_class: str | None = None, now: datetime | None = None,
) -> dict:
    """Bring one symbol's CSV up to date.

    Refetches from the last stored bar (inclusive) and merges. If that bar's
    price no longer matches — a split, a dividend, a different provider — the
    stored history is replaced by a full refetch over the same date range.
    Existing data is never destroyed on failure: on an error or an empty
    response the CSV is left exactly as it was. A bar whose session is still
    trading at `now` is never stored (see `settled`); `asset_class` defaults to
    what the asset registry says the symbol is.

    Returns {ticker, status, added, total, start, end, provider} where status
    is "ok" | "refetched" | "no_data" | "error" (with "error" holding a message).
    """
    provider = provider or provider_from_env()
    t = symbol.upper()
    now = now or datetime.now(timezone.utc)
    asset_class = asset_class or _asset_class(t)
    path = out_dir / f"{t}.csv"
    existing = read_csv(path)
    before = len(existing)

    def result(status: str, bars: list[dict], error: str | None = None) -> dict:
        out = {
            "ticker": t,
            "status": status,
            "provider": provider.name,
            "added": max(0, len(bars) - before),
            "total": len(bars),
            "start": bars[0]["date"] if bars else None,
            "end": bars[-1]["date"] if bars else None,
        }
        if error is not None:
            out["error"] = error
        return out

    start = existing[-1]["date"] if existing else DEFAULT_START
    try:
        fresh = settled(provider.fetch_daily(t, start, end), asset_class, now)
    except Exception as e:  # network/API failure: keep what we have
        logger.warning("%s: fetch from %s failed: %s — keeping existing data", t, provider.name, e)
        return result("error", existing, str(e))

    if not fresh:
        return result("no_data", existing)

    if existing and history_is_stale(existing[-1], fresh):
        logger.warning(
            "%s: stored history no longer matches %s at %s (split, dividend or "
            "provider change) — refetching the full range",
            t, provider.name, existing[-1]["date"],
        )
        try:
            full = settled(provider.fetch_daily(t, existing[0]["date"], end), asset_class, now)
        except Exception as e:
            return result("error", existing, str(e))
        if not full:
            return result("error", existing, "full refetch returned no bars")
        write_csv(path, full)
        return result("refetched", full)

    merged = merge_bars(existing, fresh) if existing else fresh
    write_csv(path, merged)
    return result("ok", merged)


def fetch_range(symbol: str, out_dir: Path, start: str, end: str | None,
                provider: Provider | None = None, *, asset_class: str | None = None,
                now: datetime | None = None) -> dict:
    """Fetch an explicit date range and overwrite the symbol's CSV.

    Like `fetch_incremental`, never stores a bar that is still forming."""
    provider = provider or provider_from_env()
    t = symbol.upper()
    try:
        bars = settled(
            provider.fetch_daily(t, start, end),
            asset_class or _asset_class(t),
            now or datetime.now(timezone.utc),
        )
    except Exception as e:
        return {"ticker": t, "status": "error", "error": str(e), "total": 0}
    if not bars:
        return {"ticker": t, "status": "no_data", "total": 0}
    write_csv(out_dir / f"{t}.csv", bars)
    return {"ticker": t, "status": "ok", "total": len(bars),
            "start": bars[0]["date"], "end": bars[-1]["date"]}


# ─── Providers ────────────────────────────────────────────────────────────────

class YFinanceProvider:
    """Yahoo Finance via yfinance, split- and dividend-adjusted (auto_adjust)."""

    name = "yfinance"

    def fetch_daily(self, symbol: str, start: str, end: str | None = None) -> list[dict]:
        try:
            import yfinance as yf
        except ImportError as e:  # optional dependency
            raise RuntimeError(
                "yfinance is not installed — pip install -e 'api/[yfinance]', "
                "or set RUSTY_FINANCE_DATA_PROVIDER=alpaca"
            ) from e
        # yfinance treats `end` as exclusive; ours is inclusive.
        end_excl = (date.fromisoformat(end) if end else date.today()) + timedelta(days=1)
        raw = yf.download(symbol, start=start, end=end_excl.isoformat(),
                          auto_adjust=True, progress=False)
        if raw is None or raw.empty:
            return []
        return yfinance_frame_to_bars(raw)


def yfinance_frame_to_bars(df) -> list[dict]:
    """Convert a yf.download frame to bar dicts. Handles multi-ticker columns."""
    import pandas as pd

    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.index.name = "Date"
    df = df.reset_index()
    out = []
    for _, r in df.iterrows():
        vol = r["Volume"]
        out.append({
            "date": pd.to_datetime(r["Date"]).strftime("%Y-%m-%d"),
            "open": float(r["Open"]),
            "high": float(r["High"]),
            "low": float(r["Low"]),
            "close": float(r["Close"]),
            "volume": 0 if pd.isna(vol) else int(vol),
        })
    out.sort(key=lambda b: b["date"])
    return out


PROVIDERS = {"yfinance": YFinanceProvider}


def provider_from_env() -> Provider:
    """The provider named by RUSTY_FINANCE_DATA_PROVIDER (default yfinance).

    An unknown name is an error, not a silent fallback: refreshing from a
    different source than the one configured would mix adjustment methods.
    """
    kind = os.getenv("RUSTY_FINANCE_DATA_PROVIDER", "yfinance").strip().lower()
    if kind == "alpaca":
        from api.alpaca import AlpacaDataProvider

        return AlpacaDataProvider.from_env()
    if kind not in PROVIDERS:
        raise ValueError(
            f"unknown RUSTY_FINANCE_DATA_PROVIDER={kind!r}; expected one of "
            f"{sorted([*PROVIDERS, 'alpaca'])}"
        )
    return PROVIDERS[kind]()
