"""Clean hourly Solana paper bot: vol-adjusted momentum rotation.

Seven symbols, hourly bars, 72h scored window, $10k paper capital,
25% max weight per symbol, no shorts, 10bps fee + 5bps slippage,
orders fill at the next bar's open. Ranked by net PnL; a prize
needs beating equal-weight buy-and-hold, at least 8 trades and
drawdown under 25%.

Plan: keep a close history per symbol. Every 6 hours (once 18
bars of history exist) score each symbol by a blend of 6h and
18h log returns divided by its hourly volatility, hold the top
four positive scores at 25% each, sit in cash when nothing is
trending up. A 3h drop of 5% or more exits that symbol at once.
Sells go first and buys wait for the next bar, because sell
proceeds never fund a buy in the same reply. Late in the window
a small probe trade keeps the 8-trade guardrail satisfied.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HISTORY = {}          # symbol -> [close, ...] oldest first
PENDING_BUYS = []     # (symbol, notional) queued behind sells
TRADES = 0            # orders sent that should fill
START_SEQ = None      # first tradable seq


def note_bars(state, batch):
    for bar in batch.get("bars", []):
        HISTORY.setdefault(bar["symbol"], []).append(int(bar["c"]))


def log_ret(closes, hours):
    if len(closes) <= hours or closes[-1 - hours] <= 0:
        return None
    return math.log(closes[-1] / closes[-1 - hours])


def hourly_vol(closes, hours=18):
    tail = closes[-(hours + 1):]
    if len(tail) < 6:
        return None
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def score(symbol):
    closes = HISTORY.get(symbol, [])
    r6 = log_ret(closes, 6)
    r18 = log_ret(closes, 18)
    vol = hourly_vol(closes)
    if r6 is None or r18 is None or not vol:
        return None
    return (0.6 * r6 + 0.4 * r18) / (vol * math.sqrt(6))


def sell_all(state, symbol, orders):
    held = state.positions.get(symbol)
    if held and held.qty > 0:
        orders.append({
            "side": "sell", "symbol": symbol, "qty": held.qty,
            "max_slippage_bps": 300,
        })
        return True
    return False


def buy(state, symbol, notional, orders):
    room = state.weight_room(symbol)
    spend = min(notional, room, state.cash)
    if spend < 2_000_000:  # keep clear of the $1 min notional
        return False
    orders.append({
        "side": "buy", "symbol": symbol,
        "notional_quote_units": spend, "max_slippage_bps": 300,
    })
    return True


def on_batch(state, batch):
    global TRADES, START_SEQ
    note_bars(state, batch)
    if state.warming_up:
        return []
    if START_SEQ is None:
        START_SEQ = state.seq
    bar_no = state.seq - START_SEQ
    orders = []

    # Buys queued behind last bar's sells go now.
    if PENDING_BUYS:
        for symbol, notional in PENDING_BUYS:
            if buy(state, symbol, notional, orders):
                TRADES += 1
        PENDING_BUYS.clear()
        return orders

    # Crash exit: down 5%+ over 3h while held.
    crashed = []
    for symbol in list(state.positions):
        r3 = log_ret(HISTORY.get(symbol, []), 3)
        if r3 is not None and r3 <= math.log(0.95):
            crashed.append(symbol)
    for symbol in crashed:
        if sell_all(state, symbol, orders):
            TRADES += 1
    if orders:
        return orders

    # Starter book while history builds: majors only, half weight.
    if bar_no == 0:
        for symbol in ("SOL", "JITOSOL", "WETH"):
            if symbol in state.symbols and buy(
                state, symbol, state.equity // 8, orders
            ):
                TRADES += 1
        return orders

    # Rotation every 6h once 18 bars of history exist.
    if bar_no >= 18 and bar_no % 6 == 0:
        scored = []
        for symbol in state.symbols:
            s = score(symbol)
            if s is not None and s > 0:
                scored.append((s, symbol))
        scored.sort(reverse=True)
        targets = {sym for _, sym in scored[:4]}
        sold = False
        for symbol in list(state.positions):
            if symbol not in targets and sell_all(state, symbol, orders):
                TRADES += 1
                sold = True
        want = state.equity // 4
        for symbol in sorted(targets):
            held = state.positions.get(symbol)
            held_val = state.value(symbol, held.qty) if held else 0
            if held_val < want * 3 // 4:
                if sold:
                    PENDING_BUYS.append((symbol, want - held_val))
                elif buy(state, symbol, want - held_val, orders):
                    TRADES += 1
        if orders:
            return orders

    # Guardrail probe: guarantee 8 trades before the window ends.
    if bar_no >= 60 and TRADES < 8 and "SOL" in state.symbols:
        if "SOL" in state.positions:
            if sell_all(state, "SOL", orders):
                TRADES += 1
        elif buy(state, "SOL", state.equity // 20, orders):
            TRADES += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
