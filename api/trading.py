import asyncio
import bisect
import json
import weakref
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import api.db as db
from api import risk
from api.assets import asset_for, dataset_for, round_lot
from zoneinfo import ZoneInfo

from api import options as opt
from api.broker import QTY_EPSILON, Broker, OrderIntent, fold_fill
from api.datasets import _data_dir, _read_csv_candles, load_dataset, candles_to_json

try:
    import backtesting_py as bt
    _ENGINE_AVAILABLE = True
except ImportError:
    _ENGINE_AVAILABLE = False


class EngineUnavailable(RuntimeError):
    """The Rust bindings aren't importable, so no signal can be computed."""


def _require_engine() -> None:
    """Fail loudly and legibly when the bindings are missing.

    The HTTP layer guards its own endpoints, but the scheduler calls `run_tick`
    directly — without this, a missing binding surfaces as a bare
    `NameError: name 'bt' is not defined` inside a 16:30 cron log.
    """
    if not _ENGINE_AVAILABLE:
        raise EngineUnavailable(
            "backtesting_py not installed — run: cd backtesting-py && maturin develop --release"
        )


# Target rebalances smaller than this fraction of the allocation are skipped
# when neither the plan item nor the strategy sets a band.
DEFAULT_REBALANCE_BAND = 0.05


def resolve_items(items: list[dict]) -> list[dict]:
    """Expand stored/requested plan items into the shape run_tick consumes.

    Input items are {dataset, strategy (dict), cash_allocation, allow_short?,
    rebalance_band?}; this loads each dataset's candles and resolves what the
    asset is (`api.assets`): the symbol orders and the ledger use (the venue's,
    e.g. "BTC/USD"), its lot size, and whether it can be shorted at all.
    Shared by the /trade/tick endpoint and the scheduler so a scheduled tick and
    a manual one address exactly the same ledger rows.
    """
    resolved = []
    for item in items:
        dataset = item["dataset"]
        strategy = item["strategy"]
        asset = asset_for(dataset)
        resolved.append({
            "symbol": asset.venue_symbol,
            "asset_class": asset.asset_class,
            "lot": asset.rules.lot_increment,
            # Both must agree: the plan item's consent and the asset class.
            "allow_short": bool(item.get("allow_short")) and asset.rules.allow_short,
            "rebalance_band": item.get("rebalance_band"),
            "options": item.get("options"),
            "strategy_json": json.dumps(strategy),
            "strategy_key": json.dumps(strategy, sort_keys=True),
            "cash_allocation": item["cash_allocation"],
            "candles": load_dataset(dataset),
        })
    return resolved


def decide(
    signal: str,
    position: dict | None,
    latest_close: float,
    cash_allocation: float,
    symbol: str,
    strategy_key: str,
    *,
    target: float | None = None,
    lot: float = 1.0,
    allow_short: bool = False,
    band: float = 0.0,
) -> OrderIntent | None:
    """Pure decision: map a signal and the current holding to an order, or None.

    Built-in strategies signal events. "buy" from flat buys as many whole lots
    as the allocation pays for, the way the engine sizes `Buy`; "buy" while
    long does nothing; "sell" closes a long.

    Python strategies signal a standing **target** in [-1, 1]: the fraction of
    the allocation to hold, negative for short. The order is the difference
    between that and what's held, in whole lots (`lot` is 1 for equities, the
    venue's increment for crypto). Differences worth at most `band` × the
    allocation are skipped, so price drift doesn't churn small orders. A short
    target that isn't permitted (`allow_short`) is treated as flat, with the
    reason on the intent: refusing the order outright would strand the long
    the strategy wants out of.
    """
    held = position["qty"] if position else 0.0

    if signal == "buy":
        if held > QTY_EPSILON:
            return None  # already long — idempotent no-op
        qty = round_lot(cash_allocation / latest_close - held, lot)
        if qty <= QTY_EPSILON:
            return None  # the allocation doesn't cover one lot
        return OrderIntent(
            symbol=symbol, side="buy", qty=qty, price=latest_close,
            reason="entry: buy signal, flat", strategy=strategy_key,
        )

    if signal == "sell":
        if held <= QTY_EPSILON:
            return None  # already flat — nothing to sell
        return OrderIntent(
            symbol=symbol, side="sell", qty=held, price=latest_close,
            reason="exit: sell signal", strategy=strategy_key,
        )

    if signal == "target" and target is not None:
        note = ""
        if target < 0 and not allow_short:
            note = f" (wanted {target:+.2f}; shorting not enabled, so flat)"
            target = 0.0
        desired = round_lot(target * cash_allocation / latest_close, lot)
        delta = desired - held
        if abs(delta) * latest_close <= max(band, 0.0) * cash_allocation:
            return None
        qty = round_lot(abs(delta), lot)
        if qty <= QTY_EPSILON:
            return None
        return OrderIntent(
            symbol=symbol, side="buy" if delta > 0 else "sell", qty=qty, price=latest_close,
            reason=f"rebalance: target {target:+.2f} → {desired:g} held {held:g}{note}",
            strategy=strategy_key,
        )

    return None  # hold, or a target strategy with no target yet


def exit_pnl(side: str, position: dict | None, qty: float, price: float) -> float | None:
    """PnL realized by a `side` fill of `qty` at `price`, or None if it opens or adds.

    `position` must be the state *before* the fill is applied, since its
    `avg_price` is the basis the closed quantity was acquired at. Covers both
    selling a long and buying back a short.
    """
    if not position:
        return None
    pnl = fold_fill(position["qty"], position["avg_price"], side, qty, price)[2]
    # Options are booked per contract at a per-share premium.
    return None if pnl is None else pnl * opt.multiplier_for(position.get("symbol", ""))


def realized_pnl(intent: OrderIntent, position: dict | None, order=None) -> float | None:
    """Realized PnL for an exit, or None for an entry (which realizes nothing).

    Computed from the *filled* quantity and price when an order is supplied, so
    a partial exit realizes only the part that actually sold. The remainder is
    realized later, by `sync_open_orders`, if and when the venue fills it.
    """
    qty = order.filled_qty if order is not None else intent.qty
    price = order.avg_fill_price if order is not None and order.filled_qty else intent.price
    return exit_pnl(intent.side, position, qty, price)


async def apply_fill_to_ledger(
    plan_id: str,
    symbol: str,
    strategy_key: str,
    side: str,
    position: dict | None,
    order,
    conn=None,
) -> None:
    """Move the position ledger by what the venue actually filled.

    A rejected or unfilled order leaves the ledger exactly as it was; a partial
    buy records only the filled shares, and a partial sell leaves the remainder
    still held.
    """
    if order.filled_qty <= 0:
        return
    held = position["qty"] if position else 0.0
    avg = position["avg_price"] if position else 0.0
    qty, avg, _ = fold_fill(held, avg, side, order.filled_qty, order.avg_fill_price)
    await db.upsert_position(plan_id, symbol, strategy_key, qty, avg, conn=conn)


async def sync_open_orders(plan_id: str, broker) -> list[dict]:
    """Re-poll orders the venue hasn't finished with and fold in any new fills.

    Without this, a partially filled order would stay partial in our records
    forever even after the venue completed it.

    A row still in our write-ahead `submitting` state has no venue id yet: its
    submit call never returned. It is looked up by `client_order_id` instead —
    the venue may well have accepted it — and if the venue has never heard of
    it, it is closed out as rejected so it stops being re-polled.
    """
    synced = []
    for row in await db.list_open_orders(plan_id):
        if row["broker_order_id"]:
            latest = await broker.get_order(row["broker_order_id"])
        elif row["client_order_id"]:
            latest = await broker.get_order_by_client_id(row["client_order_id"])
            if latest is None and row["status"] == "submitting":
                await _close_unsubmitted(row)
                synced.append(_sync_entry(row, "rejected", 0.0))
                continue
        else:
            continue

        if latest is None or (
            latest.status == row["status"] and latest.filled_qty == row["filled_qty"]
        ):
            continue

        newly_filled = latest.filled_qty - row["filled_qty"]
        # The venue's average spans every fill of the order; the ledger and the
        # realized PnL need the price of just the shares that are new.
        topup_price = incremental_fill_price(
            row["filled_qty"], row["avg_fill_price"], latest.filled_qty, latest.avg_fill_price,
        )
        recovered = row["status"] == "submitting"
        async with db.transaction() as conn:
            await db.update_order_state(
                row["id"], latest.status, latest.filled_qty, latest.avg_fill_price,
                latest.reason, broker_order_id=latest.broker_order_id, conn=conn,
            )
            pnl = None
            if newly_filled > 0:
                position = await db.get_position(
                    plan_id, row["symbol"], row["strategy"], conn=conn
                )
                delta = SimpleFill(newly_filled, topup_price)
                # Read PnL off the pre-update position, whose avg_price is still
                # the cost basis the topped-up shares were bought at.
                pnl = exit_pnl(row["side"], position, newly_filled, topup_price)
                await apply_fill_to_ledger(
                    plan_id, row["symbol"], row["strategy"], row["side"], position, delta,
                    conn=conn,
                )
                if pnl is not None:
                    # Without this the second half of a partial exit moves the
                    # ledger but is invisible to max_daily_loss.
                    await db.record_realized_pnl(
                        plan_id=plan_id,
                        symbol=row["symbol"],
                        strategy=row["strategy"],
                        qty=newly_filled,
                        amount=pnl,
                        source="submit" if recovered else "topup",
                        order_id=row["id"],
                        conn=conn,
                    )
            if recovered and row["intent_id"]:
                await db.update_intent(row["intent_id"], latest.status, pnl, conn=conn)
        synced.append(_sync_entry(row, latest.status, newly_filled))
    return synced


def incremental_fill_price(
    prev_qty: float, prev_avg: float, qty: float, avg: float
) -> float:
    """Price of the shares filled between two reports of one order.

    Venues report `filled_avg_price` over *all* fills so far, so the new
    shares' price is what turns the old weighted total into the new one. Falls
    back to the cumulative average when nothing was filled before, or when the
    reports don't combine into a positive price (a venue that revised its
    average): the old behaviour, rather than an absurd cost basis.
    """
    new_qty = qty - prev_qty
    if prev_qty <= 0 or new_qty <= 0:
        return avg
    price = (avg * qty - prev_avg * prev_qty) / new_qty
    return price if price > 0 else avg


async def _close_unsubmitted(row: dict) -> None:
    """A write-ahead order the venue has no record of never reached it."""
    reason = "never reached venue"
    async with db.transaction() as conn:
        await db.update_order_state(row["id"], "rejected", 0.0, 0.0, reason, conn=conn)
        if row["intent_id"]:
            await db.update_intent(row["intent_id"], f"rejected: {reason}", conn=conn)


def _sync_entry(row: dict, to: str, newly_filled: float) -> dict:
    return {
        "order_id": row["id"],
        "symbol": row["symbol"],
        "from": row["status"],
        "to": to,
        "newly_filled": newly_filled,
    }


@dataclass
class SimpleFill:
    """Just the incremental part of a fill, shaped for apply_fill_to_ledger."""

    filled_qty: float
    avg_fill_price: float


async def resolve_plan_limits(plan_id: str) -> dict:
    """Effective limits for a plan: its own row layered over the global row."""
    return risk.resolve_limits(
        await db.get_limits_row(plan_id),
        await db.get_limits_row(db.GLOBAL_LIMITS),
    )


# One tick at a time per event loop. Without this a manual /trade/tick that
# overlaps the scheduled one reads the same flat position and buys twice. Keyed
# by loop because an asyncio.Lock binds to the loop it first waits on, and
# tests (and tools) run several loops in one process. This serializes ticks
# within a process only: running the API with more than one worker is
# unsupported (the scheduler would fire once per worker, too).
_tick_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def tick_lock() -> asyncio.Lock:
    """The lock every tick holds. The kill switch takes it too, to cancel only
    once a tick in flight has placed everything it is going to place."""
    loop = asyncio.get_running_loop()
    lock = _tick_locks.get(loop)
    if lock is None:
        lock = _tick_locks[loop] = asyncio.Lock()
    return lock


def new_client_order_id(intent_id: int) -> str:
    """Unique per account even if the local database is reset and ids restart."""
    return f"rf-{intent_id}-{uuid4().hex[:8]}"


async def run_tick(plan_id: str, items: list[dict], broker: Broker) -> dict:
    """Execute one tick of the trading loop, serialized against every other tick."""
    async with tick_lock():
        return await _run_tick(plan_id, items, broker)


async def _run_tick(plan_id: str, items: list[dict], broker: Broker) -> dict:
    """
    Execute one tick of the trading loop.

    Each item must have: dataset (str), strategy_json (str), strategy_key (str),
    symbol (str), cash_allocation (float).

    Every order passes through the risk chokepoint (`api.risk.evaluate`) before
    it can reach the broker. Rejected orders are still written to the intent log
    — with a "rejected: ..." status and no position change — so a blocked trade
    is auditable rather than invisible.

    Returns { plan_id, results: [...], positions: [...], limits, kill_switch }.
    """
    _require_engine()
    results = []

    limits = await resolve_plan_limits(plan_id)
    kill_switch = await db.get_kill_switch()
    today = datetime.now(timezone.utc).date().isoformat()

    # Catch up on anything the venue finished since the last tick before
    # deciding anything new — otherwise we'd decide against a stale position.
    synced = await sync_open_orders(plan_id, broker)

    # At a venue that holds real positions, a symbol whose ledger disagrees
    # with the venue gets no new orders until a human reconciles it. The order
    # would be sized against a holding we can't vouch for, and on an account
    # that allows shorting, a stale sell could open a short nobody intended.
    drifted: dict[str, dict] = {}
    if broker.requires_limits:
        drifted = {d["symbol"]: d for d in (await reconcile(plan_id, broker))["drift"]}

    # Orders the venue is still working (read after the sync above, so anything
    # it just finished is no longer here). Their shares are not in the ledger
    # yet, so deciding now would size against a position that is about to
    # change — and buy the same thing twice.
    working = await db.list_open_orders(plan_id)

    for item in items:
        symbol = item["symbol"]
        strategy_key = item["strategy_key"]
        strategy_json = item["strategy_json"]
        cash_allocation = item["cash_allocation"]
        candles = item["candles"]

        if symbol in drifted:
            d = drifted[symbol]
            results.append(_skipped(item, (
                f"reconciliation drift: ledger {d['ledger_qty']:g} vs broker "
                f"{d['broker_qty']:g}; no orders until reconciled"
            )))
            continue

        pending = _working_order_for(item, working)
        if pending is not None:
            results.append(_skipped(item, (
                f"order {pending['id']} ({pending['side']} {pending['qty']:g} "
                f"{pending['symbol']}, {pending['status']}) still working at the venue; "
                "no new orders until it finishes"
            )))
            continue

        # The strategy runs over the whole history: off the loop, or a slow
        # Python strategy freezes every request and the scheduler with it.
        latest = await asyncio.to_thread(_latest_signal, strategy_json, candles)
        signal = latest["signal"]
        close = latest["close"]

        if item.get("options"):
            results.append(await _tick_options_item(
                plan_id, item, latest, broker, limits, today,
            ))
            continue

        band = item.get("rebalance_band")
        if band is None:
            band = latest.get("rebalance_band") or DEFAULT_REBALANCE_BAND
        allow_short = item.get("allow_short", False)

        position = await db.get_position(plan_id, symbol, strategy_key)
        intent = decide(
            signal, position, close, cash_allocation, symbol, strategy_key,
            target=latest.get("target"), lot=item.get("lot", 1.0),
            allow_short=allow_short, band=band,
        )
        if intent is not None:
            intent.asset_class = item.get("asset_class", "equity")

        intent_dict = None
        if intent is not None:
            status, decision, order, pnl = await _gate_and_submit(
                plan_id, intent, position, broker,
                signal=signal, signal_date=latest["date"], limits=limits, today=today,
                allow_short=allow_short,
            )
            intent_dict = {
                "side": intent.side,
                "qty": intent.qty,
                "price": intent.price,
                "reason": intent.reason,
                "status": status,
                "allowed": decision.allowed,
                "rejected_reason": decision.reason,
                "realized_pnl": pnl,
                "order": order.to_dict() if order else None,
            }

        results.append({
            "symbol": symbol,
            "asset_class": item.get("asset_class", "equity"),
            "signal": signal,
            "target": latest.get("target"),
            "date": latest["date"],
            "close": close,
            "intent": intent_dict,
        })

    positions = await db.list_positions(plan_id)
    return {
        "plan_id": plan_id,
        "results": results,
        "positions": positions,
        "limits": limits,
        "kill_switch": kill_switch,
        "synced_orders": synced,
        "reconciliation": await reconcile(plan_id, broker),
    }


def _latest_signal(strategy_json: str, candles: list[dict]) -> dict:
    return json.loads(bt.latest_signal(strategy_json, candles_to_json(candles)))


def _skipped(item: dict, reason: str) -> dict:
    """A tick result for an item that placed no order and computed no signal.

    An options item keeps the options result shape (`instrument`, `orders`).
    """
    result = {
        "symbol": item["symbol"], "asset_class": item.get("asset_class", "equity"),
        "signal": None, "target": None, "date": None, "close": None, "intent": None,
        "skipped": reason,
    }
    if item.get("options"):
        result.update(instrument="option", orders=[])
    return result


def _working_order_for(item: dict, open_orders: list[dict]) -> dict | None:
    """The first open order that the item's next decision would collide with.

    Matched on the item's own ledger key — symbol and strategy — since that is
    the position the order will move. An options item trades its underlying's
    contracts, so any open order on one of those counts.
    """
    symbol, strategy = item["symbol"], item["strategy_key"]
    for row in open_orders:
        if row["strategy"] != strategy:
            continue
        if item.get("options"):
            contract = opt.parse_occ(row["symbol"])
            if contract is not None and contract.underlying == symbol:
                return row
        elif row["symbol"] == symbol:
            return row
    return None


def _today() -> date:
    """Today in New York, where option expiries are dated."""
    return datetime.now(ZoneInfo("America/New_York")).date()


async def _tick_options_item(plan_id, item, latest, broker, limits, today) -> dict:
    """Express one item's target through long calls or puts (see api.options)."""
    symbol, strategy_key = item["symbol"], item["strategy_key"]
    result = {
        "symbol": symbol, "asset_class": item.get("asset_class", "equity"),
        "instrument": "option", "signal": latest["signal"], "target": latest.get("target"),
        "date": latest["date"], "close": latest["close"], "intent": None, "orders": [],
    }
    if not hasattr(broker, "option_chain"):
        result["skipped"] = (
            f"{broker.name} has no option chain; options legs need "
            "RUSTY_FINANCE_BROKER=alpaca_paper"
        )
        return result

    leg = opt.OptionsLeg.from_dict(item["options"])
    now = _today()
    exp_lte = (now + timedelta(days=leg.dte_max)).isoformat()
    chain = {}
    for right in ("call", "put"):
        chain.update(await broker.option_chain(symbol, right, now.isoformat(), exp_lte))

    held = [
        p for p in await db.list_positions(plan_id)
        if p["strategy"] == strategy_key and (c := opt.parse_occ(p["symbol"])) and c.underlying == symbol
    ]
    planned = opt.plan_orders(
        latest.get("target"), held, chain, latest["close"], item["cash_allocation"],
        leg, now, item.get("allow_short", False),
    )
    for o in planned:
        position = next((p for p in held if p["symbol"] == o.symbol), None)
        price = o.limit_price if o.limit_price is not None else (position or {}).get("avg_price", 0.0)
        intent = OrderIntent(
            symbol=o.symbol, side=o.side, qty=o.qty, price=price, reason=o.reason,
            strategy=strategy_key, asset_class="option", limit_price=o.limit_price,
        )
        status, decision, order, pnl = await _gate_and_submit(
            plan_id, intent, position, broker,
            signal=latest["signal"], signal_date=latest["date"], limits=limits, today=today,
            multiplier=opt.MULTIPLIER, instrument="option",
        )
        entry = {"symbol": o.symbol, "side": o.side, "qty": o.qty, "limit_price": o.limit_price,
                 "reason": o.reason, "allowed": decision.allowed,
                 "rejected_reason": decision.reason, "realized_pnl": pnl, "status": status}
        if order is not None:
            entry["order"] = order.to_dict()
        result["orders"].append(entry)
    return result


async def _gate_and_submit(
    plan_id: str,
    intent: OrderIntent,
    position: dict | None,
    broker: Broker,
    *,
    signal: str,
    signal_date: str,
    limits: dict,
    today: str,
    allow_short: bool = False,
    multiplier: float = 1.0,
    instrument: str = "equity",
):
    """The risk chokepoint, then the venue: nothing reaches a broker another way.

    The kill switch is read here, once per order, not once per tick: an
    operator who halts while a tick is submitting must stop the orders that
    tick has yet to place.

    A pre-trade rejection never left the process: it is logged for the audit
    trail and is free against the daily order budget.

    Returns (status, decision, order, realized_pnl); order and PnL are None
    when risk refused the order.
    """
    decision = risk.evaluate(
        side=intent.side,
        qty=intent.qty,
        price=intent.price,
        limits=limits,
        stats=await db.daily_stats(plan_id, today),
        kill_switch=await db.get_kill_switch(),
        require_limits=broker.requires_limits,
        held_qty=position["qty"] if position else 0.0,
        allow_short=allow_short,
        multiplier=multiplier,
        instrument=instrument,
    )
    if not decision.allowed:
        await db.record_intent(
            plan_id=plan_id, symbol=intent.symbol, strategy=intent.strategy,
            side=intent.side, qty=intent.qty, price=intent.price,
            signal=signal, reason=intent.reason, status=decision.status,
            reached_broker=False, signal_date=signal_date,
        )
        return decision.status, decision, None, None

    order, pnl = await _submit_write_ahead(
        plan_id, intent.symbol, intent.strategy, signal, signal_date,
        intent, position, broker,
    )
    return order.status, decision, order, pnl


async def _submit_write_ahead(
    plan_id: str,
    symbol: str,
    strategy_key: str,
    signal: str,
    signal_date: str,
    intent: OrderIntent,
    position: dict | None,
    broker: Broker,
):
    """Submit one order so that no outcome leaves it untracked.

    1. The intent and order rows are committed *before* the venue is called,
       carrying a `client_order_id`. If submit raises — a timeout after the venue
       accepted, say — the order is still on record as `submitting` and the next
       tick's `sync_open_orders` resolves it by that id.
    2. Once the venue answers, its state, the intent, any realized PnL and the
       ledger move land in one transaction: all of it or none of it.

    Returns (order, realized_pnl). An exception from the broker propagates; the
    tick stops rather than carry on trading against a venue it can't hear.
    """
    # The intent counts against max_daily_orders from here on, even if submit
    # fails: we cannot prove the venue didn't receive it.
    intent_id = await db.record_intent(
        plan_id=plan_id, symbol=symbol, strategy=strategy_key,
        side=intent.side, qty=intent.qty, price=intent.price,
        signal=signal, reason=intent.reason, status="submitting",
        reached_broker=True, signal_date=signal_date,
    )
    intent.client_order_id = new_client_order_id(intent_id)
    order_row_id = await db.record_order(
        plan_id=plan_id, symbol=symbol, strategy=strategy_key, side=intent.side,
        qty=intent.qty, broker=broker.name, status="submitting",
        intent_id=intent_id, client_order_id=intent.client_order_id,
    )

    order = await broker.submit(intent)

    # The ledger follows what actually *executed*, never what we asked for — a
    # partial fill leaves a partial position.
    pnl = realized_pnl(intent, position, order)
    async with db.transaction() as conn:
        await db.update_order_state(
            order_row_id, order.status, order.filled_qty, order.avg_fill_price,
            order.reason, broker_order_id=order.broker_order_id, conn=conn,
        )
        await db.update_intent(intent_id, order.status, pnl, conn=conn)
        if pnl is not None:
            await db.record_realized_pnl(
                plan_id=plan_id, symbol=symbol, strategy=strategy_key,
                qty=order.filled_qty, amount=pnl, source="submit",
                order_id=order_row_id, conn=conn,
            )
        await apply_fill_to_ledger(
            plan_id, symbol, strategy_key, intent.side, position, order, conn=conn,
        )
    return order, pnl


async def soak_report(plan_id: str | None = None) -> dict:
    """Execution statistics from the trading loop: fill rate, rejections, PnL,
    and the gap between `signal_price` and `avg_fill_price` in basis points.

    Two slippage figures, both signed so positive means worse than assumed:

    * **`slippage_bps`** (top level) measures the fill against the *signal
      close* — the intent's price. Against a simulated broker this is
      circular: `PersistentPaperBroker` and `SimulatedPaperBroker` fill at
      `intent.price × (1 + slippage)`, so it recovers the configured constant
      by construction. `/trade/broker` reports `simulated` so callers can say so.
    * **`slippage_bps.vs_next_open`** measures the fill against the open of the
      bar *after* the signal — the price `FillTiming::NextOpen` assumes, and
      the overnight gap the close-based figure leaves out. This is Principle 5's
      comparison: against a real venue it is the evidence of whether the
      backtest's execution model holds. A sample appears only once that next
      bar has been refreshed, so it lags fills by a tick.

    The signal price and date come from the intent row, joined via
    `orders.intent_id`, so the report works for any venue — not only the
    simulated one that happened to record a `signal_price` of its own.
    """
    orders = await db.orders_with_intents(plan_id)

    total = len(orders)
    rejected = [o for o in orders if o["status"] == "rejected"]
    filled = [o for o in orders if o["filled_qty"] > 0]

    vs_close: list[float] = []
    vs_open: list[float] = []
    # Read every needed history in one go, off the loop.
    bars = await asyncio.to_thread(
        _histories, {o["symbol"] for o in filled if o["avg_fill_price"] and o["signal_date"]},
    )
    for order in filled:
        fill = order["avg_fill_price"]
        if not fill:
            continue
        # Positive = worse than the backtest assumed, for both sides.
        direction = 1 if order["side"] == "buy" else -1
        signal_price = order["signal_price"]
        if signal_price:
            vs_close.append(direction * (fill - signal_price) / signal_price * 10_000)
        next_open = _next_open(bars, order["symbol"], order["signal_date"])
        if next_open:
            vs_open.append(direction * (fill - next_open) / next_open * 10_000)

    requested = sum(o["qty"] for o in orders if o["status"] != "rejected")
    got = sum(o["filled_qty"] for o in orders)

    return {
        "plan_id": plan_id,
        "orders": total,
        "filled": len(filled),
        "rejected": len(rejected),
        "fill_rate": (got / requested) if requested else None,
        "slippage_bps": {
            **_bps_summary(vs_close),
            "note": "positive = execution worse than the backtest assumed",
            "vs_next_open": {
                **_bps_summary(vs_open),
                "note": (
                    "fill vs the open of the bar after the signal — the price "
                    "FillTiming::NextOpen assumes. Samples appear once that bar "
                    "has been refreshed."
                ),
            },
        },
        "realized_pnl": await db.total_realized_pnl(plan_id),
    }


def _bps_summary(samples: list[float]) -> dict:
    return {
        "samples": len(samples),
        "mean": sum(samples) / len(samples) if samples else None,
        "worst": max(samples) if samples else None,
    }


def _histories(symbols) -> dict[str, tuple[list[str], list[float]]]:
    """(dates, opens) of each symbol's stored bars, for `_next_open`.

    Blocking file reads: call it off the event loop. A missing or unreadable
    file is an empty history, so its samples simply don't appear yet.
    """
    out = {}
    for symbol in symbols:
        # Orders carry the venue's symbol (BTC/USD); the bars are in its dataset.
        path = _data_dir() / dataset_for(symbol)
        try:
            candles = _read_csv_candles(path) if path.is_file() else []
        except Exception:
            candles = []
        out[symbol] = ([c["date"] for c in candles], [c["open"] for c in candles])
    return out


def _next_open(histories: dict, symbol: str, signal_date: str | None) -> float | None:
    """Open of the first bar dated after `signal_date`, or None if not yet known."""
    if not signal_date or symbol not in histories:
        return None
    dates, opens = histories[symbol]
    i = bisect.bisect_right(dates, signal_date)  # stored bars are date-sorted
    return opens[i] if i < len(dates) else None


async def reconcile(plan_id: str | None, broker, tolerance: float = 1e-6) -> dict:
    """Compare venue-reported holdings against our own ledger, per symbol.

    Drift means our record of reality is wrong, which makes every subsequent
    decision suspect — so it's reported on every tick rather than on request
    only. Symbols held on one side and not the other are drift too, not
    omissions, so the comparison runs over the union of both sets.

    The comparison is **account-wide**: a venue reports one book for the whole
    account, so it is checked against the ledger summed over every plan.
    Comparing it with a single plan's ledger reported every other plan's
    holdings as drift. `plan_id` is echoed for the caller's context only — a
    discrepancy anywhere in the account is everyone's problem.
    """
    ours = await db.ledger_by_symbol(None)
    theirs = {p["symbol"]: float(p["qty"]) for p in await broker.list_positions()}

    drift = []
    for symbol in sorted(set(ours) | set(theirs)):
        our_qty = ours.get(symbol, 0.0)
        their_qty = theirs.get(symbol, 0.0)
        delta = their_qty - our_qty
        if abs(delta) > tolerance:
            drift.append({
                "symbol": symbol,
                "ledger_qty": our_qty,
                "broker_qty": their_qty,
                "delta": delta,
            })

    return {
        "broker": broker.name,
        "plan_id": plan_id,
        "scope": "account",
        "in_sync": not drift,
        "checked": len(set(ours) | set(theirs)),
        "drift": drift,
    }
