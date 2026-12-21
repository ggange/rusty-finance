"""The Alpaca adapter, entirely offline: every HTTP call hits a MockTransport.

What matters most here is what must never happen: trading anywhere but the
paper venue, a credential reaching a log line, an error or a response, and a
POST being retried (a retried order is a duplicate order).
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from api import alpaca
from api.broker import OrderIntent

KEY = "PKTESTKEY1234567890"
SECRET = "s3cr3t-do-not-leak-0123456789"


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("APCA_API_KEY_ID", KEY)
    monkeypatch.setenv("APCA_API_SECRET_KEY", SECRET)
    return alpaca.Credentials.from_env()


class Venue:
    """A scripted Alpaca: routes (method, path) to handlers, records requests."""

    def __init__(self):
        self.routes = {}
        self.requests: list[httpx.Request] = []

    def on(self, method, path, handler):
        self.routes[(method, path)] = handler
        return self

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, json={"message": "not found"})
        out = handler(request)
        return out if isinstance(out, httpx.Response) else httpx.Response(200, json=out)


def client(creds, venue):
    return alpaca.AlpacaClient(creds, transport=httpx.MockTransport(venue))


def run(coro):
    return asyncio.run(coro)


ORDER = {
    "id": "a1", "client_order_id": "rf-1-abc", "status": "accepted",
    "filled_qty": "0", "filled_avg_price": None, "symbol": "AAPL",
}


# ─── Paper only, credentials safe ─────────────────────────────────────────────

def test_the_trading_host_is_the_paper_venue_and_cannot_be_overridden(creds, monkeypatch):
    monkeypatch.setenv("APCA_API_BASE_URL", "https://api.alpaca.markets")
    venue = Venue().on("GET", "/v2/account", lambda r: {"status": "ACTIVE"})
    run(client(creds, venue).account())
    assert venue.requests[0].url.host == "paper-api.alpaca.markets"


def test_missing_credentials_are_an_error_not_a_fallback(monkeypatch):
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    with pytest.raises(alpaca.AlpacaConfigError, match="APCA_API_KEY_ID"):
        alpaca.Credentials.from_env()


def test_a_key_that_isnt_a_paper_key_is_refused(monkeypatch):
    monkeypatch.setenv("APCA_API_KEY_ID", "AKLIVEKEY123456")
    monkeypatch.setenv("APCA_API_SECRET_KEY", SECRET)
    with pytest.raises(alpaca.AlpacaConfigError) as e:
        alpaca.Credentials.from_env()
    assert "paper" in str(e.value)
    assert "AKLIVEKEY123456" not in str(e.value)


def test_credentials_never_print(creds):
    assert SECRET not in repr(creds) and SECRET not in str(creds)
    assert KEY not in repr(creds)


def test_credentials_travel_only_in_headers(creds):
    venue = Venue().on("GET", "/v2/account", lambda r: {"status": "ACTIVE"})
    run(client(creds, venue).account())
    req = venue.requests[0]
    assert req.headers["APCA-API-KEY-ID"] == KEY
    assert req.headers["APCA-API-SECRET-KEY"] == SECRET
    assert SECRET not in str(req.url)


def test_errors_and_logs_never_carry_secrets(creds, caplog):
    venue = Venue().on("POST", "/v2/orders", lambda r: httpx.Response(
        403, json={"message": "insufficient buying power"}))
    caplog.set_level(logging.DEBUG)
    broker = alpaca.AlpacaPaperBroker(client(creds, venue))
    order = run(broker.submit(OrderIntent("AAPL", "buy", 1, 100.0, "r", "s", client_order_id="rf-1-x")))
    assert order.status == "rejected" and "insufficient buying power" in order.reason
    with pytest.raises(alpaca.AlpacaError) as e:
        run(_raise_500(creds))
    for text in (caplog.text, str(e.value), repr(e.value), order.reason):
        assert SECRET not in text and KEY not in text


async def _raise_500(creds):
    venue = Venue().on("GET", "/v2/account", lambda r: httpx.Response(500, text="boom"))
    await client(creds, venue).account()


# ─── Retries ──────────────────────────────────────────────────────────────────

def test_a_get_is_retried_once_on_a_server_error(creds):
    calls = []

    def flaky(r):
        calls.append(r)
        return httpx.Response(503) if len(calls) == 1 else {"status": "ACTIVE"}

    assert run(client(creds, Venue().on("GET", "/v2/account", flaky)).account())["status"] == "ACTIVE"
    assert len(calls) == 2


# The trading client (async) and the data provider (sync) must retry alike:
# one retry for a GET on a server or transport error, none for a 4xx.

def _trading_get(creds, handler):
    venue = Venue().on("GET", "/v2/account", handler)
    return venue, lambda: run(client(creds, venue).account())


def _data_get(creds, handler):
    venue = Venue().on("GET", "/v2/stocks/AAPL/bars", handler)
    return venue, lambda: provider(creds, venue).fetch_daily("AAPL", "2026-12-01")


GETS = pytest.mark.parametrize("make", [_trading_get, _data_get], ids=["trading", "data"])
OK = {"status": "ACTIVE", "bars": [], "next_page_token": None}


@GETS
def test_a_get_recovers_from_one_server_error(creds, make):
    venue, call = make(creds, lambda r: httpx.Response(503) if len(venue.requests) == 1 else OK)
    call()
    assert len(venue.requests) == 2


@GETS
def test_a_get_gives_up_after_two_server_errors(creds, make):
    venue, call = make(creds, lambda r: httpx.Response(503, text="down"))
    with pytest.raises(alpaca.AlpacaUnavailable) as e:
        call()
    assert e.value.status_code == 503
    assert len(venue.requests) == 2


@GETS
def test_a_get_retries_a_transport_error_once_then_is_unavailable(creds, make):
    def unreachable(r):
        raise httpx.ConnectError("connection refused", request=r)

    venue, call = make(creds, unreachable)
    with pytest.raises(alpaca.AlpacaUnavailable) as e:
        call()
    assert (e.value.status_code, e.value.message) == (0, "ConnectError")
    assert len(venue.requests) == 2


@GETS
def test_a_client_error_is_not_retried(creds, make):
    venue, call = make(creds, lambda r: httpx.Response(422, json={"message": "bad request"}))
    with pytest.raises(alpaca.AlpacaError) as e:
        call()
    assert not isinstance(e.value, alpaca.AlpacaUnavailable)
    assert len(venue.requests) == 1


def test_a_post_is_never_retried(creds):
    venue = Venue().on("POST", "/v2/orders", lambda r: httpx.Response(503))
    broker = alpaca.AlpacaPaperBroker(client(creds, venue))
    with pytest.raises(alpaca.AlpacaUnavailable):
        run(broker.submit(OrderIntent("AAPL", "buy", 1, 100.0, "r", "s", client_order_id="rf-1-x")))
    assert len(venue.requests) == 1  # recovery is by client_order_id, next tick


# ─── Status mapping ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,filled,expected", [
    ("new", 0, "accepted"), ("accepted", 0, "accepted"), ("pending_new", 0, "accepted"),
    ("accepted_for_bidding", 0, "accepted"), ("held", 0, "accepted"),
    ("done_for_day", 0, "accepted"), ("pending_cancel", 0, "accepted"),
    ("calculated", 5, "partially_filled"), ("partially_filled", 3, "partially_filled"),
    ("new", 2, "partially_filled"),
    ("filled", 10, "filled"),
    ("canceled", 0, "canceled"), ("expired", 0, "canceled"), ("replaced", 0, "canceled"),
    ("rejected", 0, "rejected"), ("suspended", 0, "rejected"),
    ("some_future_status", 0, "accepted"),  # unknown is open: never assume finished
])
def test_status_table(status, filled, expected):
    assert alpaca.map_status(status, filled) == expected


# ─── Broker ───────────────────────────────────────────────────────────────────

def test_an_equity_order_is_a_market_day_order_with_our_client_id(creds):
    venue = Venue().on("POST", "/v2/orders", lambda r: {**ORDER, "status": "new"})
    broker = alpaca.AlpacaPaperBroker(client(creds, venue))
    order = run(broker.submit(OrderIntent("AAPL", "buy", 33.0, 30.0, "r", "s", client_order_id="rf-1-abc")))
    body = json.loads(venue.requests[0].content)
    assert body == {"symbol": "AAPL", "qty": "33", "side": "buy", "type": "market",
                    "time_in_force": "day", "client_order_id": "rf-1-abc"}
    assert (order.broker_order_id, order.status) == ("a1", "accepted")


def test_a_crypto_order_is_gtc_with_a_fractional_qty(creds):
    venue = Venue().on("POST", "/v2/orders", lambda r: {**ORDER, "symbol": "BTC/USD"})
    broker = alpaca.AlpacaPaperBroker(client(creds, venue))
    run(broker.submit(OrderIntent("BTC/USD", "buy", 0.01666666, 60_000.0, "r", "s",
                                  client_order_id="rf-2-abc", asset_class="crypto")))
    body = json.loads(venue.requests[0].content)
    assert (body["time_in_force"], body["qty"], body["symbol"]) == ("gtc", "0.01666666", "BTC/USD")


def test_fills_are_read_from_the_venue(creds):
    venue = Venue().on("GET", "/v2/orders/a1", lambda r: {
        **ORDER, "status": "filled", "filled_qty": "33", "filled_avg_price": "30.12"})
    order = run(alpaca.AlpacaPaperBroker(client(creds, venue)).get_order("a1"))
    assert (order.status, order.filled_qty, order.avg_fill_price) == ("filled", 33.0, 30.12)


def test_an_unknown_order_is_none(creds):
    broker = alpaca.AlpacaPaperBroker(client(creds, Venue()))
    assert run(broker.get_order("missing")) is None
    assert run(broker.get_order_by_client_id("rf-9-zzz")) is None


def test_lookup_by_client_order_id(creds):
    def by_client(r):
        assert r.url.params["client_order_id"] == "rf-1-abc"
        return ORDER

    venue = Venue().on("GET", "/v2/orders:by_client_order_id", by_client)
    order = run(alpaca.AlpacaPaperBroker(client(creds, venue)).get_order_by_client_id("rf-1-abc"))
    assert order.broker_order_id == "a1"


def test_positions_are_signed_and_crypto_symbols_get_their_slash(creds):
    venue = Venue().on("GET", "/v2/positions", lambda r: [
        {"symbol": "AAPL", "qty": "10", "side": "long", "avg_entry_price": "150", "asset_class": "us_equity"},
        {"symbol": "TSLA", "qty": "-5", "side": "short", "avg_entry_price": "200", "asset_class": "us_equity"},
        {"symbol": "BTCUSD", "qty": "0.5", "side": "long", "avg_entry_price": "60000", "asset_class": "crypto"},
    ])
    pos = run(alpaca.AlpacaPaperBroker(client(creds, venue)).list_positions())
    assert [(p["symbol"], p["qty"]) for p in pos] == [("AAPL", 10.0), ("TSLA", -5.0), ("BTC/USD", 0.5)]


def test_the_kill_switch_cancels_everything_open(creds):
    venue = Venue().on("DELETE", "/v2/orders", lambda r: httpx.Response(
        207, json=[{"id": "a1", "status": 200}, {"id": "a2", "status": 200}]))
    assert run(alpaca.AlpacaPaperBroker(client(creds, venue)).cancel_open_orders()) == ["a1", "a2"]


def test_the_broker_is_a_paper_venue_that_rehearses_live():
    b = alpaca.AlpacaPaperBroker.__new__(alpaca.AlpacaPaperBroker)
    assert (b.name, b.is_live, b.simulated, b.requires_limits) == ("alpaca_paper", False, False, True)


def test_make_broker_builds_alpaca_and_never_falls_back(monkeypatch):
    from api import broker

    monkeypatch.setenv("RUSTY_FINANCE_BROKER", "alpaca_paper")
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    with pytest.raises(alpaca.AlpacaConfigError):
        broker.make_broker()
    monkeypatch.setenv("APCA_API_KEY_ID", KEY)
    monkeypatch.setenv("APCA_API_SECRET_KEY", SECRET)
    assert broker.make_broker().name == "alpaca_paper"


# ─── Market data ──────────────────────────────────────────────────────────────

def provider(creds, venue, now=None):
    return alpaca.AlpacaDataProvider(
        creds, feed="sip", transport=httpx.MockTransport(venue),
        now=lambda: now or datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc),
    )


def test_stock_bars_are_paginated_adjusted_and_dated_in_new_york(creds):
    pages = [
        {"bars": [{"t": "2026-12-16T05:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 100}],
         "next_page_token": "p2"},
        {"bars": [{"t": "2026-12-17T05:00:00Z", "o": 2, "h": 3, "l": 1.5, "c": 2.5, "v": 200}],
         "next_page_token": None},
    ]
    seen = []

    def bars(r):
        seen.append(dict(r.url.params))
        return pages[len(seen) - 1]

    venue = Venue().on("GET", "/v2/stocks/AAPL/bars", bars)
    out = provider(creds, venue).fetch_daily("AAPL", "2026-12-16", "2026-12-17")
    assert [b["date"] for b in out] == ["2026-12-16", "2026-12-17"]
    assert out[1] == {"date": "2026-12-17", "open": 2.0, "high": 3.0, "low": 1.5, "close": 2.5, "volume": 200}
    assert seen[0]["adjustment"] == "all" and seen[0]["feed"] == "sip" and seen[0]["timeframe"] == "1Day"
    assert seen[1]["page_token"] == "p2"
    assert venue.requests[0].url.host == "data.alpaca.markets"


def test_recent_sip_data_is_clamped_to_fifteen_minutes_ago(creds):
    now = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
    venue = Venue().on("GET", "/v2/stocks/AAPL/bars", lambda r: {"bars": [], "next_page_token": None})
    provider(creds, venue, now=now).fetch_daily("AAPL", "2026-12-01")
    end = datetime.fromisoformat(venue.requests[0].url.params["end"].replace("Z", "+00:00"))
    assert end <= now - timedelta(minutes=15)


def test_crypto_bars_use_the_v1beta3_endpoint_and_utc_dates(creds, tmp_path, monkeypatch):
    monkeypatch.setenv("RUSTY_FINANCE_DATA_DIR", str(tmp_path))

    def bars(r):
        assert r.url.params["symbols"] == "BTC/USD"
        return {"bars": {"BTC/USD": [
            {"t": "2026-12-17T00:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 0.25},
        ]}, "next_page_token": None}

    venue = Venue().on("GET", "/v1beta3/crypto/us/bars", bars)
    out = provider(creds, venue).fetch_daily("BTC-USD", "2026-12-17")
    assert out[0]["date"] == "2026-12-17" and out[0]["volume"] == 0.25

    from api.assets import asset_for
    a = asset_for("BTC-USD.csv")
    assert (a.asset_class, a.venue_symbol) == ("crypto", "BTC/USD")


def test_a_data_error_raises_without_secrets(creds):
    venue = Venue().on("GET", "/v2/stocks/AAPL/bars", lambda r: httpx.Response(
        403, json={"message": "subscription does not permit querying recent SIP data"}))
    with pytest.raises(alpaca.AlpacaError) as e:
        provider(creds, venue).fetch_daily("AAPL", "2026-12-01")
    assert "SIP" in str(e.value) and SECRET not in str(e.value)


# ─── Options ──────────────────────────────────────────────────────────────────

def test_the_option_chain_is_paginated_from_the_snapshots_endpoint(creds, monkeypatch):
    monkeypatch.delenv("ALPACA_OPTIONS_FEED", raising=False)
    pages = [
        {"snapshots": {"AAPL270115C00210000": {"latestQuote": {"bp": 2.0, "ap": 2.2}}},
         "next_page_token": "n2"},
        {"snapshots": {"AAPL270115C00215000": {"latestQuote": {"bp": 1.0, "ap": 1.1}}},
         "next_page_token": None},
    ]
    seen = []

    def chain(r):
        seen.append(dict(r.url.params))
        return pages[len(seen) - 1]

    venue = Venue().on("GET", "/v1beta1/options/snapshots/AAPL", chain)
    out = run(alpaca.AlpacaPaperBroker(client(creds, venue)).option_chain(
        "AAPL", "call", "2026-12-18", "2027-02-01"))
    assert sorted(out) == ["AAPL270115C00210000", "AAPL270115C00215000"]
    assert seen[0]["type"] == "call" and seen[0]["feed"] == "indicative"
    assert seen[0]["expiration_date_lte"] == "2027-02-01" and seen[1]["page_token"] == "n2"
    assert venue.requests[0].url.host == "data.alpaca.markets"


def test_an_option_order_is_a_whole_contract_day_limit(creds):
    venue = Venue().on("POST", "/v2/orders", lambda r: {**ORDER, "symbol": "AAPL270115C00210000"})
    run(alpaca.AlpacaPaperBroker(client(creds, venue)).submit(OrderIntent(
        "AAPL270115C00210000", "buy", 2.0, 2.1, "r", "s", client_order_id="rf-3-x",
        asset_class="option", limit_price=2.1)))
    body = json.loads(venue.requests[0].content)
    assert body == {"symbol": "AAPL270115C00210000", "qty": "2", "side": "buy", "type": "limit",
                    "limit_price": "2.1", "time_in_force": "day", "client_order_id": "rf-3-x"}
