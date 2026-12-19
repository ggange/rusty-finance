"""Fetch daily OHLCV into data/datasets/ — a CLI over api.marketdata.

Usage:
    python scripts/fetch_data.py AAPL MSFT SPY
    python scripts/fetch_data.py AAPL --start 2020-01-01 --end 2024-12-31
    python scripts/fetch_data.py --incremental AAPL MSFT   # append new bars only
    python scripts/fetch_data.py --provider alpaca --incremental AAPL
    make fetch TICKER=NVDA
    make refresh

The provider defaults to RUSTY_FINANCE_DATA_PROVIDER (yfinance if unset).
Incremental refreshes detect re-adjusted history (splits, dividends, a change
of provider) and refetch the full range instead of appending to a seam.
"""

import argparse
import os
import sys
from pathlib import Path

# Run from anywhere: the api package lives at the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api import marketdata  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch adjusted daily OHLCV into data/datasets/")
    parser.add_argument("tickers", nargs="+", help="Ticker symbols (e.g. AAPL MSFT SPY)")
    parser.add_argument("--start", default=marketdata.DEFAULT_START, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="End date YYYY-MM-DD (default: latest)")
    parser.add_argument("--out", default="data/datasets", help="Output directory")
    parser.add_argument("--provider", default=None, help="yfinance | alpaca (default: env or yfinance)")
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Append only bars newer than what's on disk (ignores --start/--end)",
    )
    args = parser.parse_args()

    out_dir = Path(args.out)
    if not out_dir.exists():
        print(f"Error: output directory '{out_dir}' does not exist", file=sys.stderr)
        sys.exit(1)

    if args.provider:
        os.environ["RUSTY_FINANCE_DATA_PROVIDER"] = args.provider
    provider = marketdata.provider_from_env()
    print(f"Provider: {provider.name}")

    failed = []
    for ticker in args.tickers:
        if args.incremental:
            res = marketdata.fetch_incremental(ticker, out_dir, provider)
        else:
            res = marketdata.fetch_range(ticker, out_dir, args.start, args.end, provider)
        extra = f" — {res['error']}" if res.get("error") else ""
        print(f"  {res['ticker']}: {res['status']}, {res.get('total', 0)} bars"
              f" (through {res.get('end')}){extra}")
        if res["status"] == "error":
            failed.append(res["ticker"])

    print(f"\nDone: {len(args.tickers) - len(failed)} ok, {len(failed)} failed"
          + (f" ({', '.join(failed)})" if failed else ""))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
