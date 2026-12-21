"""Broker abstraction: order intents in, order state out.

The loop never talks to a venue directly — it goes through a `Broker`. Adapters
differ in what they can do to real money, so every broker declares `is_live`,
and the risk layer refuses to submit through a live one until limits are
configured (see `api.risk.evaluate`).

Order state is deliberately richer than a status string. Real venues accept an
order and then fill it over time, partially or not at all, so `BrokerOrder`
carries `filled_qty` and `avg_fill_price` and can be re-polled via `get_order`.
`list_positions` is what reconciliation compares our ledger against.
"""

import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import count

logger = logging.getLogger(__name__)

# Terminal states — an order in one of these will never change again.
TERMINAL_STATUSES = frozenset({"filled", "rejected", "canceled"})
# Not finished: re-polled every tick. "submitting" is our own write-ahead state —
# the row exists, the venue call has not (yet) confirmed. It is open so a submit
# that failed mid-flight is resolved on the next tick instead of forgotten.
OPEN_STATUSES = frozenset({"submitting", "accepted", "partially_filled"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Below this a position is flat: float residue from fractional fills.
QTY_EPSILON = 1e-12


def fold_fill(
    held: float, avg_price: float, side: str, qty: float, price: float
) -> tuple[float, float, float | None]:
    """Apply one fill to a signed position: (new_qty, new_avg_price, realized_pnl).

    Positive quantities are long, negative short. A fill in the position's own
    direction (or from flat) adds at a weighted average price and realizes
    nothing. A fill against it closes up to the held size, realizing
    (price - avg) × closed × sign(held), and any remainder opens a new position
    the other way at the fill price. The same rule as the backtest engine's
    `Portfolio::fill`, minus commission, which the ledger doesn't carry.

    The one fold for our ledger, the simulated venues' books and realized PnL,
    so the three can't disagree about what a fill did.
    """
    if qty <= 0:
        return held, avg_price, None
    direction = 1.0 if side == "buy" else -1.0
    if abs(held) < QTY_EPSILON or (held > 0) == (direction > 0):
        new = held + direction * qty
        avg = (abs(held) * avg_price + qty * price) / abs(new)
        return new, avg, None

    closing = min(qty, abs(held))
    pnl = (price - avg_price) * closing * (1.0 if held > 0 else -1.0)
    remaining = held + direction * closing
    opening = qty - closing
    if opening > QTY_EPSILON:
        return direction * opening, price, pnl
    if abs(remaining) < QTY_EPSILON:
        return 0.0, 0.0, pnl
    return remaining, avg_price, pnl


def apply_fill(
    positions: dict[str, dict], symbol: str, side: str, qty: float, price: float
) -> None:
    """Fold a fill into an in-memory position map (signed; shorts allowed).

    Shared by the simulated brokers so they model holdings the same way; a real
    adapter reports positions from the venue instead of computing them.
    """
    pos = positions.setdefault(symbol, {"symbol": symbol, "qty": 0.0, "avg_price": 0.0})
    pos["qty"], pos["avg_price"], _ = fold_fill(pos["qty"], pos["avg_price"], side, qty, price)


@dataclass
class OrderIntent:
    symbol: str
    side: str  # "buy" | "sell"
    qty: float
    price: float
    reason: str
    strategy: str
    ts: str = field(default_factory=_now)
    # Our idempotency key, assigned and persisted *before* submit so an order
    # whose submit call never returned can still be looked up at the venue.
    client_order_id: str | None = None
    # "equity" | "crypto" | "option": decides order type and time-in-force.
    asset_class: str = "equity"
    # Set for limit orders (options trade at mid); None is a market order.
    limit_price: float | None = None


@dataclass
class BrokerOrder:
    """State of an order at the venue.

    `filled_qty` / `avg_fill_price` describe what actually executed, which is
    what the position ledger must be built from — never the requested qty.
    """

    broker_order_id: str
    status: str  # accepted | partially_filled | filled | rejected | canceled
    filled_qty: float = 0.0
    avg_fill_price: float = 0.0
    reason: str | None = None
    ts: str = field(default_factory=_now)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def to_dict(self) -> dict:
        return {
            "broker_order_id": self.broker_order_id,
            "status": self.status,
            "filled_qty": self.filled_qty,
            "avg_fill_price": self.avg_fill_price,
            "reason": self.reason,
            "ts": self.ts,
        }


class Broker(ABC):
    """A venue adapter.

    Subclasses MUST set `is_live` truthfully: it gates the fail-closed risk
    check, so understating it defeats the guardrails.
    """

    name: str = "broker"
    is_live: bool = False
    # True when fills are computed by us rather than reported by a venue. The
    # soak's slippage figure is circular against a simulated broker, and the UI
    # says so based on this — not on `is_live`, since a paper venue is neither
    # live nor simulated.
    simulated: bool = True

    @property
    def requires_limits(self) -> bool:
        """Whether the fail-closed risk check applies. Defaults to `is_live`;
        an adapter may opt in earlier (a paper venue that rehearses live)."""
        return self.is_live

    @abstractmethod
    async def submit(self, intent: OrderIntent) -> BrokerOrder:
        """Submit an order intent and return its initial state at the venue."""

    @abstractmethod
    async def get_order(self, broker_order_id: str) -> BrokerOrder | None:
        """Re-poll a previously submitted order. None if the venue doesn't know it."""

    @abstractmethod
    async def list_positions(self) -> list[dict]:
        """Venue-reported holdings as [{symbol, qty, avg_price}] — for reconciliation."""

    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        """Find an order by our idempotency key. None if the venue never saw it.

        Used to resolve a write-ahead order whose submit call failed: the venue
        may have accepted it even though we never heard back.
        """
        return None

    async def cancel_open_orders(self) -> list[str]:
        """Cancel every order the venue is still working; return their ids.

        Called when the kill switch is engaged. A venue that fills instantly
        holds nothing open, so the default cancels nothing.
        """
        return []

    async def close(self) -> None:
        """Release network resources. Called once at shutdown."""


class DryRunBroker(Broker):
    """Logs intents and fills them instantly and completely. Touches no money.

    It keeps an internal position map so reconciliation is exercised against a
    real second source of truth rather than trivially agreeing with the ledger.
    """

    name = "dry_run"
    is_live = False

    def __init__(self) -> None:
        self._orders: dict[str, BrokerOrder] = {}
        self._by_client: dict[str, str] = {}
        self._positions: dict[str, dict] = {}
        self._ids = count(1)

    async def submit(self, intent: OrderIntent) -> BrokerOrder:
        logger.info(
            "DRY-RUN %s %s qty=%.4f price=%.4f reason=%r strategy=%s",
            intent.side.upper(), intent.symbol, intent.qty, intent.price,
            intent.reason, intent.strategy,
        )
        order = BrokerOrder(
            broker_order_id=f"dry-{next(self._ids)}",
            status="filled",
            filled_qty=intent.qty,
            avg_fill_price=intent.price,
        )
        self._orders[order.broker_order_id] = order
        if intent.client_order_id:
            self._by_client[intent.client_order_id] = order.broker_order_id
        apply_fill(self._positions, intent.symbol, intent.side, intent.qty, intent.price)
        return order

    async def get_order(self, broker_order_id: str) -> BrokerOrder | None:
        return self._orders.get(broker_order_id)

    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        oid = self._by_client.get(client_order_id)
        return self._orders.get(oid) if oid else None

    async def list_positions(self) -> list[dict]:
        return [p for p in self._positions.values() if p["qty"] != 0]


class PersistentPaperBroker(Broker):
    """A simulated venue whose books live in SQLite.

    Process-memory brokers are fine for a single tick but useless for a soak:
    after a restart the venue would report nothing and reconciliation would
    scream drift at a perfectly correct ledger. This keeps the venue's own
    positions and orders in `venue_positions` / `venue_orders`, derived
    independently of our ledger so the comparison still means something.

    Not live — no money moves — but it behaves like a venue across restarts.
    """

    name = "paper_sim"
    is_live = False

    def __init__(self, fill_ratio: float = 1.0, slippage: float = 0.0,
                 reject_symbols: frozenset[str] | set[str] | None = None) -> None:
        self.fill_ratio = fill_ratio
        self.slippage = slippage
        self.reject_symbols = set(reject_symbols or ())

    async def submit(self, intent: OrderIntent) -> BrokerOrder:
        import api.db as db

        seq = await db.venue_next_order_seq(self.name)
        oid = f"{self.name}-{seq}"

        if intent.symbol in self.reject_symbols:
            order = BrokerOrder(oid, "rejected", reason="symbol rejected by venue")
            await db.venue_record_order(
                oid, self.name, intent.symbol, intent.side, intent.qty,
                order.status, reason=order.reason, signal_price=intent.price,
                client_order_id=intent.client_order_id,
            )
            return order

        filled = intent.qty * self.fill_ratio
        direction = 1 if intent.side == "buy" else -1
        price = intent.price * (1 + direction * self.slippage)

        if filled <= 0:
            status = "accepted"
        elif filled < intent.qty:
            status = "partially_filled"
        else:
            status = "filled"

        order = BrokerOrder(oid, status, filled_qty=filled,
                            avg_fill_price=price if filled else 0.0)
        await db.venue_record_order(
            oid, self.name, intent.symbol, intent.side, intent.qty, status,
            filled_qty=filled, avg_fill_price=order.avg_fill_price,
            signal_price=intent.price, client_order_id=intent.client_order_id,
        )
        if filled > 0:
            await db.venue_apply_fill(self.name, intent.symbol, intent.side, filled, price)

        logger.info(
            "PAPER-SIM %s %s req=%.4f filled=%.4f @ %.4f (signal %.4f) -> %s",
            intent.side.upper(), intent.symbol, intent.qty, filled,
            order.avg_fill_price, intent.price, status,
        )
        return order

    async def get_order(self, broker_order_id: str) -> BrokerOrder | None:
        import api.db as db

        return _venue_row_to_order(await db.venue_get_order(broker_order_id))

    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        """Survives a restart: the venue's books, and this key, are in SQLite."""
        import api.db as db

        return _venue_row_to_order(
            await db.venue_get_order_by_client_id(self.name, client_order_id)
        )

    async def list_positions(self) -> list[dict]:
        import api.db as db

        return await db.venue_positions(self.name)


def _venue_row_to_order(row: dict | None) -> BrokerOrder | None:
    if row is None:
        return None
    return BrokerOrder(
        broker_order_id=row["broker_order_id"],
        status=row["status"],
        filled_qty=row["filled_qty"],
        avg_fill_price=row["avg_fill_price"],
        reason=row["reason"],
        ts=row["updated_at"],
    )


class SimulatedPaperBroker(Broker):
    """A configurable stand-in that models the messy parts of a real venue.

    Exists so the order lifecycle — partial fills, rejections, orders that stay
    open across ticks — can be exercised before any vendor is chosen. Still not
    live: `is_live` is False and no money moves.

    `fill_ratio` < 1 produces a partial fill; `reject_symbols` rejects outright.
    """

    name = "simulated_paper"
    is_live = False

    def __init__(
        self,
        fill_ratio: float = 1.0,
        reject_symbols: frozenset[str] | set[str] | None = None,
        slippage: float = 0.0,
    ) -> None:
        self.fill_ratio = fill_ratio
        self.reject_symbols = set(reject_symbols or ())
        self.slippage = slippage
        self._orders: dict[str, BrokerOrder] = {}
        self._by_client: dict[str, str] = {}
        self._positions: dict[str, dict] = {}
        self._ids = count(1)

    async def submit(self, intent: OrderIntent) -> BrokerOrder:
        oid = f"sim-{next(self._ids)}"
        if intent.client_order_id:
            self._by_client[intent.client_order_id] = oid

        if intent.symbol in self.reject_symbols:
            order = BrokerOrder(oid, "rejected", reason="symbol rejected by venue")
            self._orders[oid] = order
            return order

        filled = intent.qty * self.fill_ratio
        # Buys slip up, sells slip down — always against us.
        direction = 1 if intent.side == "buy" else -1
        price = intent.price * (1 + direction * self.slippage)

        if filled <= 0:
            status = "accepted"
        elif filled < intent.qty:
            status = "partially_filled"
        else:
            status = "filled"

        order = BrokerOrder(oid, status, filled_qty=filled, avg_fill_price=price if filled else 0.0)
        self._orders[oid] = order
        if filled > 0:
            apply_fill(self._positions, intent.symbol, intent.side, filled, price)
        return order

    async def get_order(self, broker_order_id: str) -> BrokerOrder | None:
        return self._orders.get(broker_order_id)

    async def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        oid = self._by_client.get(client_order_id)
        return self._orders.get(oid) if oid else None

    async def list_positions(self) -> list[dict]:
        return [p for p in self._positions.values() if p["qty"] != 0]


# ─── Selection ────────────────────────────────────────────────────────────────

BROKERS = {
    "dry_run": DryRunBroker,
    "paper_sim": PersistentPaperBroker,
    "alpaca_paper": None,  # built by make_broker from env credentials (api.alpaca)
}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number — using %s", name, raw, default)
        return default


def broker_config() -> dict:
    """Which broker the loop will use, and how it's tuned."""
    kind = os.getenv("RUSTY_FINANCE_BROKER", "dry_run").strip().lower()
    if kind not in BROKERS:
        logger.warning("unknown RUSTY_FINANCE_BROKER=%r — falling back to dry_run", kind)
        kind = "dry_run"
    return {
        "kind": kind,
        "slippage": _env_float("RUSTY_FINANCE_BROKER_SLIPPAGE", 0.0),
        "fill_ratio": _env_float("RUSTY_FINANCE_BROKER_FILL_RATIO", 1.0),
    }


def make_broker() -> Broker:
    """Build the configured broker.

    Every code path that submits orders goes through here, so switching venues
    is one environment variable rather than an edit in several places.
    """
    cfg = broker_config()
    if cfg["kind"] == "alpaca_paper":
        # No fallback: missing or non-paper credentials raise, rather than
        # quietly trading somewhere other than where the operator asked.
        from api.alpaca import AlpacaPaperBroker

        return AlpacaPaperBroker.from_env()
    if cfg["kind"] == "paper_sim":
        return PersistentPaperBroker(
            fill_ratio=cfg["fill_ratio"], slippage=cfg["slippage"]
        )
    return DryRunBroker()


_broker: Broker | None = None


def get_broker() -> Broker:
    """The process-wide broker, built on first use.

    One instance per process: an in-memory venue (DryRunBroker) keeps its books
    between requests instead of reporting an empty account on every call, and a
    network adapter reuses one connection pool. Callers that need a specific
    broker (tests, tools) construct one directly instead.
    """
    global _broker
    if _broker is None:
        _broker = make_broker()
    return _broker


def reset_broker() -> None:
    """Forget the cached broker so the next `get_broker()` rebuilds it from env.

    For tests and config changes. Does not close it — use `close_broker()`.
    """
    global _broker
    _broker = None


async def close_broker() -> None:
    """Close and forget the cached broker. Called from the app's shutdown."""
    global _broker
    if _broker is not None:
        await _broker.close()
        _broker = None
