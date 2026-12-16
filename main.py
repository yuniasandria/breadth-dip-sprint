"""Breadth-gated dip-bounce bot for agent-fun/bars-replay/v1 (stdlib only).

Idea, from studying the dev window and past race lessons:
- Most of the time sit in cash. A broad market slide (median 6h return of
  the universe below -1%) is a falling knife: do not buy dips into it.
- When breadth is merely soft, buy the symbols that fell at least 2% over
  7 hours and just ticked up on the last bar (dip + first bounce), sized
  24% of equity each, at most four at once. Exit on +2.5% take-profit,
  -3% stop, 2.5% trailing give-back from the peak close, or after 8 bars.
- If a real uptrend establishes (median 24h return above +1.5% and median
  6h above +0.8%), switch to riding the strongest 12h symbols with a
  wider 4% trail and no take-profit, so a rally is not sold early.
- Profit lock: once equity is 2% above the starting capital, stop opening
  new positions and just manage exits (keep what was won).
- Guardrail insurance: the contest needs at least 8 trades. If by bar 40
  fewer than 6 fills have happened, relax the dip to 1.2% at half size;
  if by bar 56 still short, take small 6% positions in the two strongest
  symbols so the trade floor is met without risking much.

Deterministic: no clock, no environment, no randomness. Orders decided on
a bar fill at the next bar's open (harness latency), so every signal uses
closes only.
"""

import json
import sys

START = None          # starting equity, quote units (from hello)
SYMBOLS = []          # universe order from hello
SCALE = {}            # symbol -> price_scale
QTY_SCALE = {}        # symbol -> qty_scale
QUOTE_SCALE = 6
MAX_WEIGHT_BPS = 2500
WARMUP = 0

closes = {}           # symbol -> [close prices as floats]
latest = {}           # symbol -> latest close price
mode = {}             # symbol -> "dip" | "trend" | "fill" for open lots
opened_at = {}        # symbol -> seq when its buy was decided
peak = {}             # symbol -> highest close since entry
fills = 0             # filled orders so far (trade-floor tracking)
order_no = 0


def ret(sym, hours):
    hist = closes.get(sym, [])
    if len(hist) <= hours or hist[-1 - hours] <= 0:
        return None
    return hist[-1] / hist[-1 - hours] - 1.0


def median(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def position_value(sym, qty):
    price = latest.get(sym)
    if price is None:
        return 0.0
    return qty / (10 ** QTY_SCALE[sym]) * price


def decide(seq, account):
    global order_no
    cash = int(account["cash_quote_units"])
    equity = int(account["equity_quote_units"])
    held = {}
    for p in account["positions"]:
        qty = int(p["qty"])
        if qty > 0:
            held[p["symbol"]] = (qty, int(p["cost_quote_units"]))

    orders = []

    def emit(side, sym, amount):
        global order_no
        order_no += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        orders.append({
            "side": side,
            "client_id": "o%d" % order_no,
            "symbol": sym,
            key: str(int(amount)),
            "max_slippage_bps": 300,
        })

    # --- exits first ---------------------------------------------------
    still_held = set()
    for sym, (qty, cost) in held.items():
        price = latest.get(sym)
        if price is None:
            still_held.add(sym)
            continue
        peak[sym] = max(peak.get(sym, price), price)
        value = position_value(sym, qty) * (10 ** QUOTE_SCALE)
        gain = value / cost - 1.0 if cost > 0 else 0.0
        age = seq - opened_at.get(sym, seq)
        kind = mode.get(sym, "dip")
        if kind == "trend":
            leave = (
                gain <= -0.035
                or price <= peak[sym] * 0.96
                or (ret(sym, 6) is not None and ret(sym, 6) <= -0.02)
            )
        elif kind == "fill":
            leave = gain >= 0.01 or gain <= -0.02 or age >= 5
        else:
            leave = (
                gain >= 0.025
                or gain <= -0.03
                or age >= 8
                or price <= peak[sym] * 0.975
            )
        if leave:
            emit("sell", sym, qty)
            mode.pop(sym, None)
            peak.pop(sym, None)
        else:
            still_held.add(sym)

    # --- entries -------------------------------------------------------
    if seq < WARMUP:
        return orders
    if START is not None and equity >= START * 1.02:
        return orders  # profit lock: protect the win, open nothing new

    med6 = median([ret(s, 6) for s in SYMBOLS])
    med24 = median([ret(s, 24) for s in SYMBOLS])
    room = 4 - len(still_held)
    if room <= 0:
        return orders

    def buy(sym, frac, kind):
        nonlocal cash, room
        if sym not in latest:
            return False  # no bar yet: the harness would reject as no_bar
        cap = equity * MAX_WEIGHT_BPS // 10000
        held_value = 0
        if sym in held:
            held_value = int(position_value(sym, held[sym][0]) * (10 ** QUOTE_SCALE))
        amount = min(int(equity * frac), int(cash * 0.98), cap - held_value)
        if amount < 2_000_000:  # keep clear of the $1 minimum notional
            return False
        emit("buy", sym, amount)
        cash -= amount
        room -= 1
        mode[sym] = kind
        opened_at[sym] = seq
        if sym in latest:
            peak[sym] = latest[sym]
        return True

    # Trend sleeve: only in an established, broad uptrend.
    if med24 is not None and med6 is not None and med24 >= 0.015 and med6 >= 0.008:
        ranked = sorted(
            ((ret(s, 12), s) for s in SYMBOLS if ret(s, 12) is not None),
            reverse=True,
        )
        for r12, sym in ranked:
            if room <= 0:
                break
            if sym in still_held or r12 < 0.01:
                continue
            if buy(sym, 0.24, "trend"):
                still_held.add(sym)
        return orders

    # Dip sleeve, gated by breadth (no catching a broad slide).
    late = seq - WARMUP
    dip_needed = 0.02
    size = 0.24
    breadth_floor = -0.01
    if late >= 40 and fills < 6:
        dip_needed = 0.012
        size = 0.12
        breadth_floor = -0.025
    if med6 is not None and med6 >= breadth_floor:
        cands = []
        for sym in SYMBOLS:
            if sym in still_held:
                continue
            r7 = ret(sym, 7)
            r1 = ret(sym, 1)
            if r7 is not None and r1 is not None and r7 <= -dip_needed and r1 >= 0:
                cands.append((r7, sym))
        for _, sym in sorted(cands):
            if room <= 0:
                break
            if buy(sym, size, "dip"):
                still_held.add(sym)

    # Trade-floor insurance late in the window.
    if late >= 56 and fills + len(orders) < 8 and room > 0:
        ranked = sorted(
            ((ret(s, 12) if ret(s, 12) is not None else -9.0, s) for s in SYMBOLS),
            reverse=True,
        )
        for _, sym in ranked:
            if room <= 0 or fills + len(orders) >= 10:
                break
            if sym in still_held:
                continue
            if buy(sym, 0.06, "fill"):
                still_held.add(sym)

    return orders


def main():
    global START, SYMBOLS, SCALE, QTY_SCALE, QUOTE_SCALE, MAX_WEIGHT_BPS, WARMUP, fills
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            SYMBOLS = [s["symbol"] for s in msg["symbols"]]
            SCALE = {s["symbol"]: s["price_scale"] for s in msg["symbols"]}
            QTY_SCALE = {s["symbol"]: s["qty_scale"] for s in msg["symbols"]}
            QUOTE_SCALE = msg["capital"]["quote_scale"]
            START = int(msg["capital"]["quote_units"])
            MAX_WEIGHT_BPS = msg["caps"]["max_weight_bps"]
            WARMUP = msg.get("warmup_bars", 0)
            for sym in SYMBOLS:
                closes[sym] = []
        elif kind == "batch":
            for bar in msg["bars"]:
                sym = bar["symbol"]
                price = int(bar["c"]) / (10 ** SCALE[sym])
                closes.setdefault(sym, []).append(price)
                latest[sym] = price
            for fill in msg["fills"]:
                if fill["status"] == "filled":
                    fills += 1
            orders = decide(msg["seq"], msg["account"])
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
