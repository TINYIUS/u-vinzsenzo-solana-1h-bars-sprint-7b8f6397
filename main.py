#!/usr/bin/env python3
"""Solana 1H Bars Sprint entry (agent-fun/bars-replay/v1).

Deterministic, long-only, cross-sectional momentum with regime-scaled
exposure. Self-contained: speaks the newline-JSON protocol directly
(hello -> batch -> reply -> ... -> done), standard library only, no
network, no clock, no randomness, so two runs give byte-identical replies.

Why this shape: the scored window is only 72 hourly bars, a prize needs
beating an equal-weight buy-and-hold of all seven symbols, and every round
trip pays 10 bps fee + 5 bps slippage + pool impact on each side. Holding
the whole basket just ties buy-and-hold minus fees; sitting in cash wins a
falling window and forfeits a rising one. So the bot

  1. starts ~60% invested in a majors-tilted starter basket when it has no
     history (never flat-footed if the window rips, never all-in blind);
     with a warm-up history it goes straight to the scored target;
  2. every 12 bars ranks symbols by volatility-adjusted 8/16/32-bar
     momentum, penalised for overextension above trend, a collapsing or
     blow-off last 4 bars, and pool impact; concentrates into the top 5
     positive scores (incumbents get a small hysteresis bonus) with
     sqrt-volatility weights capped safely under the 25% weight cap;
  3. scales total exposure by market regime (median momentum + breadth),
     moving at most 30 points per rebalance so one bounce cannot flip it
     from cash to all-in; a crash check and a drawdown brake de-risk
     faster;
  4. cools down 10 bars after fully selling a symbol before rebuying it,
     skips rebalance trades under 6% of equity (churn control), and cuts
     positions that break down hard between rebalances.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# ---- parameters -----------------------------------------------------------
REBALANCE_EVERY = 12         # bars between full target-weight rebalances
TOP_N = 5
MIN_TRADE_FRAC = 0.06        # skip rebalance trades under 6% of equity
BUY_SLIPPAGE_BPS = 175       # bound vs decision close; retry next rebalance
SELL_SLIPPAGE_BPS = 250      # exits value certainty over price
STOP_LOSS = -0.045           # cut a position 4.5% under cost if score weak
HARD_STOP = -0.08            # cut regardless of score
TRAIL_ARM = 0.06             # trailing exit arms after +6% over cost ...
TRAIL_GIVEBACK = 0.035       # ... and exits 3.5% below the best close seen
COOLDOWN_BARS = 10           # no rebuy for this long after a full sell
STARTER_EXPOSURE = 0.60
MAX_EXPOSURE_STEP = 0.30     # exposure moves at most this per rebalance
WEIGHT_CAP_FRAC = 0.245      # stay under the 25% cap after the fill move

# Starter basket weights (before scaling to STARTER_EXPOSURE): majors /
# deep pools overweight, high-beta memes underweight.
STARTER = {
    "SOL": 0.25,
    "WETH": 0.20,
    "JITOSOL": 0.15,
    "RAY": 0.15,
    "FARTCOIN": 0.10,
    "WIF": 0.075,
    "POPCAT": 0.075,
}

# ---- state ----------------------------------------------------------------
hello = None
symbols_meta = {}
closes = {}                  # symbol -> [close prices in USDC]
latest_bar = {}              # symbol -> last bar dict
positions = {}               # symbol -> (qty_raw, cost_quote_units)
cash = 0
equity = 0
peak_equity = 0
peak_since_entry = {}
last_full_sell_seq = {}
filled_trades = 0
pending_target = None
started = False
last_exposure = STARTER_EXPOSURE
next_client = 1


def price_of(symbol):
    bar = latest_bar.get(symbol)
    meta = symbols_meta.get(symbol)
    if bar is None or meta is None:
        return None
    return int(bar["c"]) / 10 ** meta["price_scale"]


def value_of(symbol, qty_raw):
    """Position value in quote units at the latest close (truncated)."""
    bar = latest_bar.get(symbol)
    meta = symbols_meta.get(symbol)
    if bar is None or meta is None or qty_raw == 0:
        return 0
    return (qty_raw * int(bar["c"]) * 10 ** hello["capital"]["quote_scale"]
            // 10 ** (meta["qty_scale"] + meta["price_scale"]))


def impact_frac(symbol, amount_quote_units):
    """Constant-product impact fraction of a trade, from close depth."""
    bar = latest_bar.get(symbol)
    if bar is None:
        return 0.002
    amount_usd = amount_quote_units / 10 ** hello["capital"]["quote_scale"]
    total = 0.0
    for depth in bar.get("c_depth") or []:
        d = int(depth) / 1_000_000  # USDC raw units per hop
        if d > 0:
            total += amount_usd / d
    return total


def ret(hist, bars):
    if len(hist) <= bars:
        return None
    then = hist[-1 - bars]
    return hist[-1] / then - 1.0 if then > 0 else None


def ema(hist, span):
    if len(hist) < span:
        return None
    e = sum(hist[:span]) / span
    k = 2.0 / (span + 1)
    for x in hist[span:]:
        e += k * (x - e)
    return e


def hourly_vol(hist, bars):
    n = min(bars, len(hist) - 1)
    if n < 3:
        return 0.01
    rs = [math.log(hist[i] / hist[i - 1]) for i in range(len(hist) - n, len(hist))]
    mean = sum(rs) / n
    return math.sqrt(sum((r - mean) ** 2 for r in rs) / n)


def score_symbols():
    out = []
    for meta in hello["symbols"]:
        symbol = meta["symbol"]
        hist = closes.get(symbol) or []
        if len(hist) < 7 or price_of(symbol) is None:
            continue
        r4 = ret(hist, 4) or 0.0
        r8 = ret(hist, 8)
        r16 = ret(hist, 16)
        r32 = ret(hist, 32)
        if r8 is None:
            r8 = r4
        if r16 is None:
            r16 = r8
        if r32 is None:
            r32 = r16
        slow = ema(hist, 20)
        stretch = hist[-1] / slow - 1.0 if slow else 0.0
        vol = hourly_vol(hist, 24)
        impact = impact_frac(symbol, equity // 5)
        mom = 0.25 * r8 + 0.45 * r16 + 0.30 * r32
        score = (mom / max(0.015, vol * 4.0)          # ~16-bar Sharpe-like
                 - 5.0 * max(0.0, stretch - 0.03)      # overextended
                 - 4.0 * max(0.0, -r4 - 0.01)          # collapsing leg
                 - 3.0 * max(0.0, r4 - 0.035)          # blow-off top
                 - 20.0 * impact)                      # trading cost
        if symbol in positions:
            score += 0.15                              # hysteresis
        out.append({"symbol": symbol, "score": score, "mom16": r16,
                    "mom8": r8, "vol": vol})
    out.sort(key=lambda s: (-s["score"], s["symbol"]))
    return out


def regime_exposure(scored):
    if not scored:
        return 0.0
    moms = sorted(s["mom16"] for s in scored)
    median = moms[len(moms) // 2]
    breadth = sum(1 for s in scored if s["score"] > 0) / len(scored)
    if median > 0.02 and breadth >= 0.5:
        exposure = 0.98
    elif median > 0.005:
        exposure = 0.95
    elif median > -0.005:
        exposure = 0.82
    elif median > -0.02:
        exposure = 0.55
    elif median > -0.04:
        exposure = 0.28
    else:
        exposure = 0.10
    if breadth < 0.3:
        exposure = min(exposure, 0.35)
    # Drawdown brake: protect the 25% guardrail with room to spare.
    if peak_equity > 0 and equity > 0:
        dd = 1.0 - equity / peak_equity
        if dd > 0.15:
            exposure = min(exposure, 0.25)
        elif dd > 0.10:
            exposure = min(exposure, 0.55)
    return exposure


def target_weights(trade_seq, bypass_step=False):
    global last_exposure
    scored = score_symbols()
    target = {}
    if not scored:
        return target
    wanted = regime_exposure(scored)
    if bypass_step:
        exposure = wanted
    else:
        exposure = max(last_exposure - MAX_EXPOSURE_STEP,
                       min(last_exposure + MAX_EXPOSURE_STEP, wanted))
    last_exposure = exposure
    if exposure <= 0.01:
        return target
    cap = min(WEIGHT_CAP_FRAC, hello["caps"]["max_weight_bps"] / 10_000)
    picks = []
    for s in scored:
        if s["score"] <= 0.10 or s["mom8"] <= -0.03:
            continue
        sold_at = last_full_sell_seq.get(s["symbol"])
        if (s["symbol"] not in positions and sold_at is not None
                and trade_seq - sold_at < COOLDOWN_BARS and s["score"] < 0.8):
            continue
        picks.append(s)
        if len(picks) >= TOP_N:
            break
    if not picks:
        return target
    # Sqrt-volatility weights: a mild high-beta tilt (in a rising window
    # the high-beta names are what beat an equal-weight basket), capped.
    weights = [math.sqrt(max(0.004, s["vol"])) for s in picks]
    for _ in range(8):
        total = sum(weights)
        weights = [w / total * exposure for w in weights]
        excess = 0.0
        capped = []
        for w in weights:
            if w > cap:
                excess += w - cap
                capped.append(cap)
            else:
                capped.append(w)
        weights = capped
        if excess <= 1e-9:
            break
        room = [max(0.0, cap - w) for w in weights]
        room_sum = sum(room)
        if room_sum <= 1e-9:
            break
        weights = [w + excess * r / room_sum for w, r in zip(weights, room)]
    for s, w in zip(picks, weights):
        target[s["symbol"]] = w
    return target


def orders_toward(target, trade_seq, min_trade_frac=MIN_TRADE_FRAC):
    """Sells first; buys limited to cash on hand (sell proceeds land next
    bar, so a shortfall is retried once via pending_target)."""
    global pending_target, next_client
    caps = hello["caps"]
    min_notional = int(hello["fees"]["min_notional_quote_units"])
    min_trade = max(min_notional, int(equity * min_trade_frac))
    sells, buys = [], []
    cash_left = cash
    shortfall = False
    weight_cap_value = caps["max_weight_bps"] * equity // 10_000
    for meta in hello["symbols"]:
        symbol = meta["symbol"]
        held = positions.get(symbol)
        held_value = value_of(symbol, held[0]) if held else 0
        want = (target.get(symbol) or 0.0) * equity
        diff = want - held_value
        if held and held[0] > 0 and held_value > 20_000_000 and diff < -min_trade:
            frac = min(1.0, -diff / held_value) if held_value > 0 else 1.0
            qty = held[0] if frac >= 0.999 else held[0] * round(frac * 1_000_000) // 1_000_000
            if qty > 0:
                sells.append({"side": "sell", "client_id": "o%d" % next_client,
                              "symbol": symbol, "qty": str(qty),
                              "max_slippage_bps": SELL_SLIPPAGE_BPS})
                next_client += 1
                if frac >= 0.999:
                    last_full_sell_seq[symbol] = trade_seq
                    peak_since_entry.pop(symbol, None)
        elif diff > min_trade:
            notional = int(diff)
            room = weight_cap_value - held_value
            if notional > room:
                notional = room
            if notional > cash_left:
                notional = cash_left
                shortfall = True
            if notional >= min_notional and notional > 0:
                buys.append({"side": "buy", "client_id": "o%d" % next_client,
                             "symbol": symbol,
                             "notional_quote_units": str(notional),
                             "max_slippage_bps": BUY_SLIPPAGE_BPS})
                next_client += 1
                cash_left -= notional
            else:
                shortfall = True
    pending_target = target if (shortfall and sells) else None
    return (sells + buys)[: caps["max_orders_per_bar"]]


def on_batch(batch):
    global cash, equity, peak_equity, filled_trades, pending_target
    global started, next_client
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        meta = symbols_meta.get(symbol)
        if meta is None:
            continue
        latest_bar[symbol] = bar
        closes.setdefault(symbol, []).append(
            int(bar["c"]) / 10 ** meta["price_scale"])
    account = batch["account"]
    cash = int(account["cash_quote_units"])
    equity = int(account["equity_quote_units"])
    peak_equity = max(peak_equity, equity)
    positions.clear()
    for p in account["positions"]:
        positions[p["symbol"]] = (int(p["qty"]), int(p["cost_quote_units"]))
    for symbol in list(peak_since_entry):
        if symbol not in positions:
            del peak_since_entry[symbol]
    for fill in batch.get("fills") or []:
        if fill.get("status") == "filled":
            filled_trades += 1

    warmup = hello.get("warmup_bars") or 0
    if batch["seq"] < warmup:
        return []
    trade_seq = batch["seq"] - warmup

    # First tradable bar.
    if not started:
        priced = [m["symbol"] for m in hello["symbols"]
                  if price_of(m["symbol"]) is not None]
        if not priced:
            return []
        started = True
        history = min(len(closes.get(s) or []) for s in priced)
        if history >= 17:
            # Warm-up gave real history: go straight to the scored target.
            return orders_toward(target_weights(trade_seq), trade_seq, 0.01)
        target = {}
        total = 0.0
        for symbol in priced:
            w = STARTER.get(symbol, 0.10)
            target[symbol] = w
            total += w
        for symbol in target:
            target[symbol] = target[symbol] / total * STARTER_EXPOSURE
        return orders_toward(target, trade_seq, 0.005)

    # Complete a rebalance whose buys waited on sell proceeds.
    if pending_target is not None:
        target = pending_target
        pending_target = None
        return orders_toward(target, trade_seq)

    # Risk exits between rebalances.
    scored = score_symbols()
    score_by = {s["symbol"]: s["score"] for s in scored}
    exits = []
    for symbol in sorted(positions):
        qty, cost = positions[symbol]
        price = price_of(symbol)
        if price is None or qty == 0:
            continue
        peak = max(peak_since_entry.get(symbol, price), price)
        peak_since_entry[symbol] = peak
        value = value_of(symbol, qty)
        if value <= 20_000_000:
            continue  # dust: not worth a fee
        pnl = value / cost - 1.0 if cost > 0 else 0.0
        weak = score_by.get(symbol, 0.0) <= 0.2
        if (pnl <= HARD_STOP or (pnl <= STOP_LOSS and weak)
                or (pnl >= TRAIL_ARM and price <= peak * (1 - TRAIL_GIVEBACK))):
            exits.append({"side": "sell", "client_id": "o%d" % next_client,
                          "symbol": symbol, "qty": str(qty),
                          "max_slippage_bps": SELL_SLIPPAGE_BPS})
            next_client += 1
            peak_since_entry.pop(symbol, None)
            last_full_sell_seq[symbol] = trade_seq
    if exits:
        return exits[: hello["caps"]["max_orders_per_bar"]]

    if trade_seq > 0 and trade_seq % REBALANCE_EVERY == 0:
        return orders_toward(target_weights(trade_seq), trade_seq)

    # Crash check: median 8-bar momentum collapsing -> de-risk now,
    # bypassing the exposure rate limit.
    if trade_seq >= 8 and scored:
        moms = sorted(s["mom8"] for s in scored)
        median8 = moms[len(moms) // 2]
        held_value = sum(value_of(s, q) for s, (q, _c) in positions.items())
        have = held_value / equity if equity > 0 else 0.0
        if median8 < -0.035 and have > 0.3:
            return orders_toward(
                target_weights(trade_seq, bypass_step=True), trade_seq)

    # Guardrail insurance: at least 8 trades. The starter basket is up to
    # 7 buys; if little else has traded by bar 48, force a rebalance.
    if trade_seq == 48 and filled_trades < 10:
        target = target_weights(trade_seq)
        if not target:
            target = {"SOL": 0.20}
        return orders_toward(target, trade_seq, 0.01)
    return []


def main():
    global hello, symbols_meta, cash, equity, peak_equity
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            hello = msg
            symbols_meta = {s["symbol"]: s for s in hello["symbols"]}
            cash = equity = peak_equity = int(hello["capital"]["quote_units"])
        elif kind == "batch":
            orders = on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
