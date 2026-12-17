"""7-symbol hourly trend bot for agent-fun/bars-replay/v1.

Strategy (long only, deterministic, no clock/env/random):
- Each bar, record every symbol's latest close from the batch.
- Score each symbol by a blend of its 6h and 24h close-to-close returns
  plus the fast/slow EMA gap (EMA6 vs EMA18), all from recorded bars.
- Hold at most 4 symbols whose 6h return is positive, fast EMA is above
  slow EMA, and blended score clears a 1.5% threshold (looser entries
  churned fees away on the dev window and its mirrored uptrend).
  Each new position is sized at 20% of equity (under the 25% cap).
- Symmetric exits: sell the whole position at +5% or -5% versus its
  fee-inclusive cost, on a trend reversal (6h return < -0.8% and fast
  EMA below slow EMA), or after a 30-bar maximum hold.
- A per-symbol cooldown after any order prevents churn on consecutive
  bars; fees (10 bps) plus slippage (5 bps) make over-trading costly.
- Guardrail pacing: the sprint needs at least 8 trades, so if fewer
  than 8 orders have been sent by scored bar 44 the entry bar relaxes
  (smaller 12% clips, near-flat 6h return allowed) instead of sitting
  out the window; conversely no fresh buys open in the last 6 scored
  bars unless that trade count is still short, because a position
  opened there mostly pays fees. A 6h move above +12% is treated as a
  blowoff and never chased.
Orders decided on one bar fill at the next bar's open, per the protocol.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")
MAX_POSITIONS = 4
POSITION_FRACTION = 0.20
ENTRY_SCORE_MIN = 0.015
TAKE_PROFIT = 0.05
STOP_LOSS = -0.05
REVERSAL_RET6 = -0.008
MAX_HOLD_BARS = 30
COOLDOWN_BARS = 3
MAX_SLIPPAGE_BPS = 300
BLOWOFF_RET6 = 0.12
PACE_FROM_BAR = 44
LATE_BAR = 66
MIN_TRADES = 8
PACE_FRACTION = 0.12

closes = {symbol: [] for symbol in SYMBOLS}
ema_fast = {}
ema_slow = {}
last_order_seq = {}
entry_seq = {}
orders_sent = 0


def _ema(previous, value, span):
    if previous is None:
        return value
    alpha = 2.0 / (span + 1.0)
    return previous + alpha * (value - previous)


def _return(symbol, bars_back):
    series = closes[symbol]
    if len(series) <= bars_back or series[-1 - bars_back] <= 0:
        return None
    return series[-1] / series[-1 - bars_back] - 1.0


def _score(symbol):
    ret6 = _return(symbol, 6)
    if ret6 is None:
        return None, None
    ret24 = _return(symbol, 24)
    if ret24 is None:
        ret24 = _return(symbol, max(1, len(closes[symbol]) - 1)) or 0.0
    fast = ema_fast.get(symbol)
    slow = ema_slow.get(symbol)
    ema_gap = (fast / slow - 1.0) if fast and slow else 0.0
    score = 0.45 * ret6 + 0.35 * ret24 + 0.20 * ema_gap
    return score, ret6


def on_batch(state, batch):
    global orders_sent
    seq = state.seq

    for bar in batch.get("bars", []):
        symbol = bar.get("symbol")
        if symbol in closes:
            close = int(bar["c"])
            closes[symbol].append(close)
            ema_fast[symbol] = _ema(ema_fast.get(symbol), float(close), 6)
            ema_slow[symbol] = _ema(ema_slow.get(symbol), float(close), 18)
    for symbol in SYMBOLS:
        if closes[symbol] and len(closes[symbol]) < seq + 1:
            closes[symbol].append(closes[symbol][-1])

    if state.warming_up:
        return []

    orders = []

    # Exits first: symmetric +/-5% versus fee-inclusive cost, reversal, max hold.
    for symbol, holding in sorted(state.positions.items()):
        if symbol not in closes or holding.qty <= 0:
            continue
        value = state.value(symbol, holding.qty)
        pnl_ratio = (value / holding.cost - 1.0) if holding.cost > 0 else 0.0
        _, ret6 = _score(symbol)
        fast = ema_fast.get(symbol)
        slow = ema_slow.get(symbol)
        reversal = (
            ret6 is not None
            and ret6 < REVERSAL_RET6
            and fast is not None
            and slow is not None
            and fast < slow
        )
        held_bars = seq - entry_seq.get(symbol, seq)
        if pnl_ratio >= TAKE_PROFIT or pnl_ratio <= STOP_LOSS or reversal or held_bars >= MAX_HOLD_BARS:
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            last_order_seq[symbol] = seq
            entry_seq.pop(symbol, None)
            orders_sent += 1

    selling = {order["symbol"] for order in orders}
    held_after = [s for s in state.positions if s not in selling]
    slots = MAX_POSITIONS - len(held_after)
    if slots <= 0:
        return orders

    scored_bar = seq - state.warmup_bars
    pacing = scored_bar >= PACE_FROM_BAR and orders_sent < MIN_TRADES
    if scored_bar >= LATE_BAR and not pacing:
        return orders
    score_min = -0.002 if pacing else ENTRY_SCORE_MIN
    ret6_min = -0.002 if pacing else 0.0
    fraction = PACE_FRACTION if pacing else POSITION_FRACTION

    ranked = []
    for symbol in SYMBOLS:
        if symbol in state.positions or symbol in selling:
            continue
        if seq - last_order_seq.get(symbol, -100) < COOLDOWN_BARS:
            continue
        score, ret6 = _score(symbol)
        if score is None or ret6 is None:
            continue
        fast = ema_fast.get(symbol)
        slow = ema_slow.get(symbol)
        if ret6 <= ret6_min or ret6 > BLOWOFF_RET6 or score < score_min:
            continue
        if fast is None or slow is None or fast <= slow:
            continue
        ranked.append((score, symbol))
    ranked.sort(reverse=True)

    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    cash = state.cash
    for _score_value, symbol in ranked[:slots]:
        target = int(state.equity * fraction)
        room = state.weight_room(symbol)
        amount = min(target, room, cash)
        if amount < min_notional:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        cash -= amount
        last_order_seq[symbol] = seq
        entry_seq[symbol] = seq
        orders_sent += 1

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
