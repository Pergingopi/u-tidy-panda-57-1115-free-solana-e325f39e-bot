"""Slow hands on hourly Solana bars.

Seventy-two bars, no warm-up: twelve of them are for watching.
After that the book is rebalanced every twelve bars toward the
symbols whose 12/24/48-hour climb survives a volatility haircut,
never more than four names or 24% in one, and the whole book
shrinks toward cash when the median symbol is falling. A name
7% under its entry is sold whatever the calendar says. The
dev window punished churn roughly sevenfold, so patience is
the strategy; momentum only chooses where the patience sits.

Standard library only; deterministic; no clock or network.
"""

import math
import os
import statistics
import sys
from dataclasses import dataclass

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

QUOTE = 1_000_000  # quote units per USDC


@dataclass(frozen=True)
class Params:
    warmup_bars: int = 12        # bars of watching before any order
    cadence: int = 12            # bars between rebalances
    max_names: int = 4
    name_cap: float = 0.24       # weight ceiling per symbol
    full_book: float = 0.94      # invested fraction in a rising tape
    weak_tape: float = 0.35      # exposure multiplier, median falling
    flat_tape: float = 0.70      # exposure multiplier, median barely up
    stop: float = -0.07          # cut a position this far under entry
    dust_usdc: float = 5.0       # smaller trades are fee noise
    slippage_bps: int = 300


P = Params()
HORIZONS = ((12, 3.0), (24, 2.0), (48, 1.0))


def momentum(closes):
    """Weighted log-return over the horizons, per unit of vol.

    Returns None while fewer than thirteen closes exist: the
    shortest horizon must be real, not padded.
    """
    if len(closes) <= HORIZONS[0][0]:
        return None
    weighted = 0.0
    weight_sum = 0.0
    for horizon, weight in HORIZONS:
        if len(closes) > horizon:
            weighted += weight * math.log(closes[-1] / closes[-1 - horizon])
            weight_sum += weight
    if not weight_sum:
        return None
    recent = closes[-25:]
    steps = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent))]
    vol = statistics.pstdev(steps) if len(steps) > 2 else 0.01
    return (weighted / weight_sum) / max(vol, 0.002) * 0.01


def desired_weights(scores, barred):
    """Score-proportional weights for the strongest rising names.

    ``barred`` names (stopped out this bar) are excluded even if
    their score still looks fine. Exposure follows breadth: the
    median score decides how much of the book is invested at all.
    """
    known = [v for v in scores.values() if v is not None]
    if not known:
        return {}
    order = sorted(scores, key=lambda s: -(scores[s] if scores[s] is not None else -9e9))
    chosen = [s for s in order[:P.max_names]
              if scores[s] is not None and scores[s] > 0 and s not in barred]
    if not chosen:
        return {}
    median = statistics.median(known)
    invested = P.full_book
    if median < 0:
        invested *= P.weak_tape
    elif median < 0.002:
        invested *= P.flat_tape
    strength = {s: max(scores[s], 0.0005) for s in chosen}
    total = sum(strength.values())
    weights = {s: min(P.name_cap, invested * strength[s] / total) for s in chosen}
    # A capped name leaves money on the table; pass it to the rest.
    for _ in range(3):
        leftover = invested - sum(weights.values())
        room = [s for s in chosen if weights[s] < P.name_cap - 1e-9]
        if leftover <= 1e-9 or not room:
            break
        for s in room:
            weights[s] = min(P.name_cap, weights[s] + leftover / len(room))
    return weights


class Rotation:
    """Stateful callback: close history, entry marks, bar count."""

    def __init__(self):
        self.history = {}
        self.entry_mark = {}
        self.seen = -1

    def _held_usdc(self, state, symbol):
        holding = state.positions.get(symbol)
        return state.value(symbol, holding.qty) / QUOTE if holding else 0.0

    def _stopped_out(self, state):
        out = set()
        for symbol in state.positions:
            mark = self.entry_mark.get(symbol)
            close = state.close(symbol)
            if mark and close and close / mark - 1 < P.stop:
                out.add(symbol)
        return out

    def _sell_orders(self, state, weights, equity, barred):
        orders = []
        for symbol in sorted(state.positions):
            held = self._held_usdc(state, symbol)
            want = 0.0 if symbol in barred else weights.get(symbol, 0.0) * equity
            if held - want <= P.dust_usdc or held <= 0:
                continue
            share = min(1.0, (held - want) / held)
            qty = int(state.positions[symbol].qty * share)
            if qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                               "max_slippage_bps": P.slippage_bps})
                if share > 0.98:
                    self.entry_mark.pop(symbol, None)
        return orders

    def _buy_orders(self, state, weights, equity):
        orders = []
        cash = state.cash / QUOTE
        for symbol in sorted(weights):
            gap = weights[symbol] * equity - self._held_usdc(state, symbol)
            spend = min(gap, state.weight_room(symbol) / QUOTE, cash * 0.999)
            if spend <= P.dust_usdc:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": int(spend * QUOTE),
                           "max_slippage_bps": P.slippage_bps})
            cash -= spend
            if symbol not in self.entry_mark and state.close(symbol):
                self.entry_mark[symbol] = state.close(symbol)
        return orders

    def on_batch(self, state, batch):
        self.seen += 1
        for bar in batch["bars"]:
            self.history.setdefault(bar["symbol"], []).append(int(bar["c"]))
        equity = state.equity / QUOTE
        if equity <= 0:
            return []
        barred = self._stopped_out(state)
        due = self.seen >= P.warmup_bars and (self.seen - P.warmup_bars) % P.cadence == 0
        if not due and not barred:
            return []
        weights = {}
        if due:
            scores = {s: momentum(self.history.get(s, [])) for s in state.symbols}
            weights = desired_weights(scores, barred)
        # Sells before buys: proceeds cannot fund a same-bar buy,
        # and trimming first frees room under the weight cap.
        orders = self._sell_orders(state, weights, equity, barred)
        orders += self._buy_orders(state, weights, equity)
        return orders[:16]


makefun_bars.run(Rotation().on_batch)
