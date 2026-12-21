"""Alpaca: paper trading (equities, crypto) and daily market data.

**Paper only, by construction.** The trading host is hard-coded to
`https://paper-api.alpaca.markets` and nothing reads an override; live keys
don't authenticate there. Key IDs that don't look like paper keys ("PK…") are
refused before any request is made, as a second guard: the prefix is a
convention rather than a documented contract, so if Alpaca ever changes it,
this fails closed (no trading) rather than open.

**Credentials** come only from APCA_API_KEY_ID and APCA_API_SECRET_KEY. They
travel in request headers and nowhere else: never in a URL, a log line, an
exception or an API response. `Credentials` masks itself when printed.

**Failure handling.** A 4xx is `AlpacaError` (the venue answered, and said no);
a 5xx, timeout or connection failure is `AlpacaUnavailable`. GETs are retried
once. POSTs never are: a retried order can be a duplicate order. A submit that
fails mid-flight is resolved on the next tick by our `client_order_id` instead
(see `api.trading._submit_write_ahead`).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import httpx

from api.broker import Broker, BrokerOrder, OrderIntent

logger = logging.getLogger(__name__)

PAPER_TRADING_URL = "https://paper-api.alpaca.markets"  # deliberately not configurable
DATA_URL = "https://data.alpaca.markets"
NEW_YORK = ZoneInfo("America/New_York")
# Free plans may not query SIP data newer than 15 minutes; a minute of margin.
SIP_DELAY = timedelta(minutes=16)
_CRYPTO_STEM = re.compile(r"^([A-Z0-9]{2,10})[-/]?(USD|USDT|USDC)$")


class AlpacaConfigError(RuntimeError):
    """Missing or unacceptable configuration. Raised before any request."""


class AlpacaError(RuntimeError):
    """Alpaca answered with an error (4xx). Carries Alpaca's message only."""

    def __init__(self, status_code: int, message: str):
        super().__init__(f"Alpaca {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class AlpacaUnavailable(AlpacaError):
    """Alpaca couldn't be reached or failed (5xx, timeout, connection)."""


# ─── Credentials ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Credentials:
    key_id: str = field(repr=False)
    secret: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "Credentials":
        key_id = os.environ.get("APCA_API_KEY_ID", "").strip()
        secret = os.environ.get("APCA_API_SECRET_KEY", "").strip()
        if not key_id or not secret:
            raise AlpacaConfigError(
                "Alpaca needs APCA_API_KEY_ID and APCA_API_SECRET_KEY (paper-trading keys); "
                "put them in .env, which is gitignored"
            )
        if not key_id.startswith("PK"):
            raise AlpacaConfigError(
                "refusing APCA_API_KEY_ID: it doesn't look like a paper-trading key (paper "
                "keys start with 'PK'). This app trades Alpaca paper accounts only."
            )
        return cls(key_id, secret)

    def headers(self) -> dict[str, str]:
        return {"APCA-API-KEY-ID": self.key_id, "APCA-API-SECRET-KEY": self.secret}

    def __repr__(self) -> str:  # dataclass(repr=False) fields would still name the class
        return "Credentials(key_id=***, secret=***)"

    __str__ = __repr__


def _error_from(resp: httpx.Response) -> AlpacaError:
    """An exception carrying Alpaca's message, never the request (and its headers)."""
    try:
        message = str(resp.json().get("message") or resp.reason_phrase)
    except Exception:  # noqa: BLE001 — non-JSON body
        message = resp.reason_phrase or "error"
    cls = AlpacaUnavailable if resp.status_code >= 500 else AlpacaError
    return cls(resp.status_code, message[:500])


# ─── Retry policy (shared by the async and sync clients) ──────────────────────
#
# One retry, for idempotent reads only, on a server or transport error. Never
# for a POST or DELETE: a retried order is a duplicate order, so an unknown
# outcome is left to the write-ahead row and client_order_id instead.


def _attempts(method: str) -> int:
    return 2 if method == "GET" else 1


def _unreachable(e: httpx.TransportError) -> AlpacaUnavailable:
    return AlpacaUnavailable(0, type(e).__name__)


def _retryable(resp: httpx.Response) -> bool:
    return resp.status_code >= 500


def _decode(resp: httpx.Response, method: str, path: str, allow_404: bool) -> Any:
    """The response body, None for an allowed 404, or the error it carries."""
    if resp.status_code == 404 and allow_404:
        return None
    if resp.status_code >= 400:
        err = _error_from(resp)
        logger.warning("alpaca %s %s → %s", method, path, err)
        raise err
    return resp.json() if resp.content else None


# ─── Async trading client ─────────────────────────────────────────────────────


class AlpacaClient:
    """The trading API, plus account reads. One connection pool per process."""

    def __init__(self, creds: Credentials, *, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 10.0):
        self._http = httpx.AsyncClient(
            base_url=PAPER_TRADING_URL, headers=creds.headers(), timeout=timeout,
            transport=transport,
        )
        # Option quotes come from the market data host.
        self._data = httpx.AsyncClient(
            base_url=DATA_URL, headers=creds.headers(), timeout=timeout, transport=transport,
        )

    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       json: Any = None, allow_404: bool = False, data: bool = False) -> Any:
        http = self._data if data else self._http
        attempts = _attempts(method)
        for attempt in range(1, attempts + 1):
            try:
                resp = await http.request(method, path, params=params, json=json)
            except httpx.TransportError as e:
                if attempt < attempts:
                    continue
                raise _unreachable(e) from None
            if _retryable(resp) and attempt < attempts:
                continue
            return _decode(resp, method, path, allow_404)
        raise AssertionError("unreachable")

    async def account(self) -> dict:
        return await self._request("GET", "/v2/account")

    async def submit_order(self, body: dict) -> dict:
        return await self._request("POST", "/v2/orders", json=body)

    async def get_order(self, order_id: str) -> dict | None:
        return await self._request("GET", f"/v2/orders/{order_id}", allow_404=True)

    async def get_order_by_client_id(self, client_order_id: str) -> dict | None:
        return await self._request(
            "GET", "/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id}, allow_404=True,
        )

    async def list_positions(self) -> list[dict]:
        return await self._request("GET", "/v2/positions")

    async def cancel_all_orders(self) -> list[dict]:
        return await self._request("DELETE", "/v2/orders") or []

    async def option_chain(self, underlying: str, params: dict) -> dict:
        """OCC symbol → snapshot (latestQuote etc.), across every page."""
        out, token = {}, None
        while True:
            page = await self._request(
                "GET", f"/v1beta1/options/snapshots/{underlying}", data=True,
                params={**params, **({"page_token": token} if token else {})},
            )
            out.update(page.get("snapshots") or {})
            token = page.get("next_page_token")
            if not token:
                return out

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._data.aclose()


# ─── Status mapping ───────────────────────────────────────────────────────────

_TERMINAL = {
    "filled": "filled",
    "canceled": "canceled",
    "expired": "canceled",
    "replaced": "canceled",  # we never replace; if it happens, this leg is dead
    "rejected": "rejected",
    "suspended": "rejected",
}


def map_status(alpaca_status: str, filled_qty: float) -> str:
    """Alpaca's order status as ours.

    Anything not known to be finished (new, accepted, pending_*, held,
    done_for_day, calculated, and any status Alpaca adds later) is open, so it
    keeps being polled. Assuming an unknown status was terminal could leave a
    live order untracked.
    """
    if alpaca_status in _TERMINAL:
        return _TERMINAL[alpaca_status]
    return "partially_filled" if filled_qty > 0 else "accepted"


def _to_order(raw: dict) -> BrokerOrder:
    filled = float(raw.get("filled_qty") or 0.0)
    return BrokerOrder(
        broker_order_id=raw["id"],
        status=map_status(raw.get("status", ""), filled),
        filled_qty=filled,
        avg_fill_price=float(raw.get("filled_avg_price") or 0.0),
        reason=None if raw.get("status") not in ("rejected", "suspended") else raw.get("status"),
    )


def _fmt_qty(qty: float) -> str:
    """A quantity as Alpaca wants it: no float noise, at most 9 decimals."""
    text = f"{qty:.9f}".rstrip("0").rstrip(".")
    return text or "0"


def _venue_symbol(symbol: str, asset_class: str) -> str:
    """Alpaca reports crypto positions without the slash (BTCUSD); orders use it."""
    if asset_class == "crypto" and "/" not in symbol:
        m = _CRYPTO_STEM.match(symbol)
        if m:
            return f"{m.group(1)}/{m.group(2)}"
    return symbol


# ─── Broker ───────────────────────────────────────────────────────────────────


class AlpacaPaperBroker(Broker):
    """Orders against an Alpaca paper account.

    Equities go in as market `day` orders. Submitted after the close (the
    scheduler ticks at 16:30 ET), they queue and fill at the next open, which
    is the backtest's NextOpen assumption. Crypto trades around the clock and
    takes `gtc` orders, fractional to the asset's increment.

    Not live, not simulated: fills come from Alpaca's paper engine, not from
    us. `requires_limits` is on, so the risk check fails closed exactly as it
    will for a live venue, and paper is a real rehearsal.
    """

    name = "alpaca_paper"
    is_live = False
    simulated = False

    def __init__(self, client: AlpacaClient):
        self.client = client

    @property
    def requires_limits(self) -> bool:
        return True

    @classmethod
    def from_env(cls) -> "AlpacaPaperBroker":
        return cls(AlpacaClient(Credentials.from_env()))

    async def option_chain(self, underlying: str, right: str, exp_gte: str, exp_lte: str) -> dict:
        """Contracts and latest quotes for one side of an underlying's chain.

        The feed is ALPACA_OPTIONS_FEED, default "indicative": free, but its
        quotes are modified, so a limit at its mid is an approximation of the
        real market. "opra" needs an OPRA subscription.
        """
        feed = os.environ.get("ALPACA_OPTIONS_FEED", "indicative").strip().lower() or "indicative"
        return await self.client.option_chain(underlying, {
            "feed": feed, "type": right, "expiration_date_gte": exp_gte,
            "expiration_date_lte": exp_lte, "limit": 1000,
        })

    async def submit(self, intent: OrderIntent) -> BrokerOrder:
        crypto = intent.asset_class == "crypto"
        body = {
            "symbol": intent.symbol,
            "qty": _fmt_qty(intent.qty),
            "side": intent.side,
            "type": "market",
            "time_in_force": "gtc" if crypto else "day",
            "client_order_id": intent.client_order_id,
        }
        if intent.limit_price is not None:
            body["type"] = "limit"
            body["limit_price"] = _fmt_qty(intent.limit_price)
        if intent.asset_class == "option":
            # Options take day (or gtc) only and trade only in regular hours.
            body["time_in_force"] = "day"
        # Key order matches what Alpaca documents; it doesn't care, tests read easier.
        body = {k: body[k] for k in ("symbol", "qty", "side", "type", "limit_price",
                                     "time_in_force", "client_order_id") if k in body}
        try:
            raw = await self.client.submit_order(body)
        except AlpacaUnavailable:
            raise  # unknown outcome: the write-ahead row resolves it next tick
        except AlpacaError as e:
            # The venue answered and refused: the order never existed there.
            return BrokerOrder(broker_order_id=f"refused:{intent.client_order_id}",
                               status="rejected", reason=e.message)
        return _to_order(raw)

    async def get_order(self, broker_order_id: str) -> BrokerOrder | None:
        if broker_order_id.startswith("refused:"):
            return None
        raw = await self.client.get_order(broker_order_id)
        return _to_order(raw) if raw else None

    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        raw = await self.client.get_order_by_client_id(client_order_id)
        return _to_order(raw) if raw else None

    async def list_positions(self) -> list[dict]:
        out = []
        for p in await self.client.list_positions():
            asset_class = "crypto" if p.get("asset_class") == "crypto" else "equity"
            qty = abs(float(p["qty"])) * (-1.0 if p.get("side") == "short" else 1.0)
            out.append({
                "symbol": _venue_symbol(p["symbol"], asset_class),
                "qty": qty,
                "avg_price": float(p.get("avg_entry_price") or 0.0),
            })
        return out

    async def cancel_open_orders(self) -> list[str]:
        return [str(r["id"]) for r in await self.client.cancel_all_orders()]

    async def close(self) -> None:
        await self.client.aclose()


# ─── Market data (sync: marketdata runs providers in a worker thread) ─────────


class AlpacaDataProvider:
    """Daily bars from Alpaca's market data API.

    Stocks: split- and dividend-adjusted (`adjustment=all`), from the feed in
    ALPACA_DATA_FEED (default "iex", which every account can read; "sip" is
    the consolidated tape). On free plans SIP history can't include the last
    15 minutes, so the end is clamped. Bars are stamped at midnight New York
    time, so their date is taken in that zone.

    Crypto ("BTC-USD" or "BTC/USD"): the v1beta3 US endpoint, with UTC days.
    Fetching a crypto symbol records it in the asset registry, so the dataset
    is traded as crypto under its venue symbol.
    """

    name = "alpaca"

    def __init__(self, creds: Credentials, *, feed: str = "iex",
                 transport: httpx.BaseTransport | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 timeout: float = 20.0):
        self.feed = feed
        self._now = now
        self._http = httpx.Client(base_url=DATA_URL, headers=creds.headers(),
                                  timeout=timeout, transport=transport)

    @classmethod
    def from_env(cls) -> "AlpacaDataProvider":
        feed = os.environ.get("ALPACA_DATA_FEED", "iex").strip().lower() or "iex"
        return cls(Credentials.from_env(), feed=feed)

    def _get(self, path: str, params: dict) -> dict:
        attempts = _attempts("GET")
        for attempt in range(1, attempts + 1):
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as e:
                if attempt < attempts:
                    continue
                raise _unreachable(e) from None
            if _retryable(resp) and attempt < attempts:
                continue
            return _decode(resp, "GET", path, allow_404=False)
        raise AssertionError("unreachable")

    def _paginate(self, path: str, params: dict, pick: Callable[[dict], list]) -> list[dict]:
        out, token = [], None
        while True:
            page = self._get(path, {**params, **({"page_token": token} if token else {})})
            out.extend(pick(page))
            token = page.get("next_page_token")
            if not token:
                return out

    def fetch_daily(self, symbol: str, start: str, end: str | None = None) -> list[dict]:
        m = _CRYPTO_STEM.match(symbol.upper())
        if m and symbol.upper() not in {"USD"}:
            return self._crypto(symbol.upper(), f"{m.group(1)}/{m.group(2)}", start, end)
        return self._stock(symbol.upper(), start, end)

    def _stock(self, symbol: str, start: str, end: str | None) -> list[dict]:
        latest = self._now() - SIP_DELAY
        end_dt = latest
        if end:
            day_end = datetime.combine(date.fromisoformat(end) + timedelta(days=1),
                                       datetime.min.time(), NEW_YORK)
            end_dt = min(day_end.astimezone(timezone.utc), latest)
        params = {
            "timeframe": "1Day", "start": start, "end": _rfc3339(end_dt),
            "adjustment": "all", "feed": self.feed, "limit": 10000,
        }
        raw = self._paginate(f"/v2/stocks/{symbol}/bars", params, lambda p: p.get("bars") or [])
        return [_bar(b, NEW_YORK) for b in raw]

    def _crypto(self, stem: str, venue: str, start: str, end: str | None) -> list[dict]:
        params = {"symbols": venue, "timeframe": "1Day", "start": start, "limit": 10000}
        if end:
            params["end"] = _rfc3339(datetime.combine(
                date.fromisoformat(end) + timedelta(days=1), datetime.min.time(), timezone.utc,
            ) - timedelta(seconds=1))
        raw = self._paginate("/v1beta3/crypto/us/bars", params,
                             lambda p: (p.get("bars") or {}).get(venue) or [])
        from api.assets import register

        dataset_stem = stem.replace("/", "-")
        register(f"{dataset_stem}.csv", symbol=dataset_stem, asset_class="crypto", venue_symbol=venue)
        return [_bar(b, timezone.utc) for b in raw]

    def close(self) -> None:
        self._http.close()


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _bar(b: dict, tz) -> dict:
    ts = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(tz)
    return {
        "date": ts.date().isoformat(),
        "open": float(b["o"]), "high": float(b["h"]), "low": float(b["l"]),
        "close": float(b["c"]), "volume": b["v"],
    }
