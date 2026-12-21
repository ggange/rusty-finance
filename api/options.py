"""Expressing a strategy's target through options, on paper. Long premium only.

The strategy still runs on the **underlying's** daily bars, exactly as it
backtests. A plan item with an options leg turns its target into option
positions instead of shares:

* target > 0 → buy calls; target < 0 → buy puts (needs the item's
  `allow_short`, as consent to bearish exposure); 0 → close.
* Contract: the strike nearest underlying × (1 ± moneyness_pct) (above for
  calls, below for puts, so a positive moneyness is out of the money), expiring
  `dte_min`..`dte_max` days out, with a two-sided quote.
* Size: floor(|target| × allocation ÷ (premium × 100)) contracts.
* A held contract with fewer than `roll_dte` days left is closed and replaced,
  so nothing is held into expiry. An assignment that slips through anyway
  shows up as reconciliation drift.

**Never backtested.** Option premia depend on volatility and time decay that a
backtest over the underlying's bars doesn't model, so the results the UI shows
for such an item are the underlying's. **Never written**: selling an option you
don't hold is refused by `api.risk.evaluate`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Optional

MULTIPLIER = 100  # shares per US equity option contract

_OCC = re.compile(r"^([A-Z]{1,6}\d?)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")


@dataclass(frozen=True)
class Contract:
    symbol: str
    underlying: str
    expiry: date
    right: str  # "call" | "put"
    strike: float
    mid: Optional[float] = None


def parse_occ(symbol: str) -> Optional[Contract]:
    """An OCC option symbol (AAPL270115C00212500) as a Contract; None otherwise."""
    m = _OCC.match(symbol or "")
    if not m:
        return None
    root, yy, mm, dd, cp, strike = m.groups()
    return Contract(
        symbol=symbol, underlying=root, expiry=date(2000 + int(yy), int(mm), int(dd)),
        right="call" if cp == "C" else "put", strike=int(strike) / 1000,
    )


def multiplier_for(symbol: str) -> int:
    """Units per quantity: 100 for an option contract, 1 for anything else."""
    return MULTIPLIER if parse_occ(symbol) else 1


@dataclass(frozen=True)
class OptionsLeg:
    dte_min: int = 20
    dte_max: int = 45
    moneyness_pct: float = 0.0
    roll_dte: int = 7

    @classmethod
    def from_dict(cls, raw: dict | None) -> "OptionsLeg":
        leg = cls(**{k: v for k, v in (raw or {}).items() if v is not None})
        if not 1 <= leg.dte_min <= leg.dte_max:
            raise ValueError("options leg needs 1 <= dte_min <= dte_max")
        if not 0 <= leg.roll_dte < leg.dte_min:
            raise ValueError("roll_dte must be below dte_min, or a new contract would roll at once")
        if not 0 <= leg.moneyness_pct < 0.5:
            raise ValueError("moneyness_pct must be in [0, 0.5)")
        return leg


def _quote(snapshot: dict) -> Optional[float]:
    q = (snapshot or {}).get("latestQuote") or {}
    bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
    if bid <= 0 or ask <= 0 or ask < bid:
        return None  # one-sided or crossed: no price we'd trust
    return (bid + ask) / 2


def limit_price(mid: float) -> float:
    """Mid rounded to a valid tick: $0.01 under $3, $0.05 from $3 up."""
    tick = 0.01 if mid < 3 else 0.05
    return round(round(mid / tick) * tick, 2)


def select_contract(chain: dict, underlying_price: float, right: str,
                    leg: OptionsLeg, today: date) -> Optional[Contract]:
    """The contract to open, from an OCC-keyed snapshot map, or None."""
    sign = 1 if right == "call" else -1
    target_strike = underlying_price * (1 + sign * leg.moneyness_pct)
    best, best_key = None, None
    for symbol, snap in chain.items():
        c = parse_occ(symbol)
        if c is None or c.right != right:
            continue
        dte = (c.expiry - today).days
        mid = _quote(snap)
        if not leg.dte_min <= dte <= leg.dte_max or mid is None:
            continue
        key = (abs(c.strike - target_strike), dte, c.strike)
        if best_key is None or key < best_key:
            best, best_key = Contract(**{**c.__dict__, "mid": mid}), key
    return best


def contracts_for(target: float, allocation: float, premium: float) -> int:
    if premium <= 0:
        return 0
    return int(math.floor(abs(target) * allocation / (premium * MULTIPLIER) + 1e-9))


@dataclass(frozen=True)
class OptionOrder:
    symbol: str
    side: str
    qty: float
    limit_price: Optional[float]
    reason: str


def plan_orders(target: Optional[float], held: list[dict], chain: dict, underlying_price: float,
                allocation: float, leg: OptionsLeg, today: date,
                allow_short: bool) -> list[OptionOrder]:
    """Orders that move the held option positions to what the target wants.

    `held` is this item's option positions ({symbol, qty, avg_price}). Closes
    come first, so the cash they free funds the opening buy.
    """
    if target is None:
        return []
    want = "call" if target > 0 else "put" if target < 0 else None
    if want == "put" and not allow_short:
        want = None

    def mid_of(symbol):
        m = _quote(chain.get(symbol, {}))
        return limit_price(m) if m else None  # unquoted: close at market

    orders, candidates = [], []
    for pos in held:
        if pos["qty"] <= 0:
            continue
        c = parse_occ(pos["symbol"])
        dte = (c.expiry - today).days
        why = None
        if want is None:
            why = f"close: target {target:+.2f}"
        elif c.right != want:
            why = f"close: target {target:+.2f} wants {want}s"
        elif dte < leg.roll_dte:
            why = f"roll: {dte} days to expiry"
        if why:
            orders.append(OptionOrder(pos["symbol"], "sell", pos["qty"], mid_of(pos["symbol"]), why))
        else:
            candidates.append((c.expiry, pos))

    # The target is one position. If more than one contract still qualifies (a
    # roll whose close expired unfilled leaves old and new both held), keep the
    # furthest-dated, which rolls last, and close the others.
    kept = None
    if candidates:
        candidates.sort(key=lambda ep: (ep[0], ep[1]["symbol"]))
        kept = candidates[-1][1]
        for _, pos in candidates[:-1]:
            orders.append(OptionOrder(pos["symbol"], "sell", pos["qty"], mid_of(pos["symbol"]),
                                      f"close: consolidate into {kept['symbol']}"))

    if want is None:
        return orders
    if kept is not None:
        mid = _quote(chain.get(kept["symbol"], {}))
        if mid is None:
            return orders
        n = contracts_for(target, allocation, mid)
        delta = n - kept["qty"]
        # Resize only beyond a contract's worth and 5% of the allocation, so
        # day-to-day premium moves don't churn orders.
        if abs(delta) >= 1 and abs(delta) * mid * MULTIPLIER > 0.05 * allocation:
            orders.append(OptionOrder(kept["symbol"], "buy" if delta > 0 else "sell",
                                      abs(delta), limit_price(mid), f"resize to {n} contracts"))
        return orders

    c = select_contract(chain, underlying_price, want, leg, today)
    if c is not None:
        n = contracts_for(target, allocation, c.mid)
        if n > 0:
            orders.append(OptionOrder(c.symbol, "buy", float(n), limit_price(c.mid),
                                      f"open: target {target:+.2f} → {n} {want}s"))
    return orders
