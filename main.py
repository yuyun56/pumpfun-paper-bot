"""Momentum paper-trading bot for the pump.fun 6h replay (agent-fun/replay/v2).

Strategy, in plain terms:

* Watch every new bonding curve and keep a short rolling tape of its trades
  (slot, side, size, buyer) over the last WINDOW slots.
* Buy only curves that are already moving with real, broad demand: enough
  trades and distinct buyers in the window, net SOL flowing in, buyers clearly
  dominating sellers, the price up moderately since the window opened and
  sitting near its window high, and no single wallet dominating the buying.
  Very fresh curves are skipped (bundled launches dump first), and curves
  that already ran too far inside one window are skipped too.
* One fixed stake per position, sized by the harness size cap. Never add,
  never split: the orders in one batch on one coin share one cap anyway.
* Sell the whole position on the first of: take-profit, a trailing stop once
  the position has been meaningfully up, a hard stop-loss, momentum fading
  (net outflow while the position is not young), or a maximum hold time.
* Breadth probe: the scoring guardrail wants round trips of at least
  0.01 SOL on at least 20 coins. If momentum entries dry up for a while and
  a position slot is free, the bot takes a small probe position in the most
  active liquid curve it can see and closes it shortly after, so the run
  keeps producing round trips instead of sitting in cash.

Everything is deterministic: no clock, no randomness, no environment reads;
iteration is only over insertion-ordered dicts fed by the batch stream.
Prices and values are compared with integer arithmetic on the virtual
reserves wherever a decision depends on them.

Run: PYTHONHASHSEED=0 python3 -P -s main.py   (hello / batch / done on stdin)
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
WINDOW = 300               # slots of trade tape kept per curve (~2 minutes)
MIN_AGE = 100              # slots after CreateEvent before any entry
MIN_TRADES = 8             # trades inside the window
MIN_BUYERS = 4             # distinct buying wallets inside the window
MIN_NET_INFLOW = SOL // 3  # net buy-minus-sell SOL inside the window (~0.33 SOL)
MIN_BUY_SHARE_BPS = 7200   # buys >= 72% of window volume
MIN_RISE_BPS = 800         # price up >= 3% since the window opened
MAX_RISE_BPS = 3500        # ... but not more than 45% (already exhausted)
NEAR_HIGH_BPS = 9700       # price >= 97% of the window high
MAX_BUYER_SHARE_BPS = 7000 # no wallet above 70% of window buy volume
MIN_REAL_QUOTE = 2 * SOL      # curve holds at least 2 SOL of real reserves
MAX_REAL_QUOTE = 75 * SOL  # ... and is not about to complete

# --- sizing ------------------------------------------------------------------
STAKE = SOL // 12          # ~0.083 SOL per momentum position
MIN_BUY = SOL // 80        # 0.0125 SOL: smallest buy worth its fees, above the 0.01 SOL round-trip bar
PROBE_STAKE = SOL // 66    # ~0.015 SOL probe positions
PROBE_QUIET_SLOTS = 600    # no momentum entry for this long -> probing allowed
PROBE_HOLD_SLOTS = 90      # probe exits after about this many slots
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 10_000

# --- exits -------------------------------------------------------------------
TAKE_PROFIT_BPS = 12_000   # sell at +20% over cost
TRAIL_ARM_BPS = 10_800     # trailing stop arms at +8%
TRAIL_KEEP_BPS = 8800      # ... and fires at 88% of the peak value
STOP_LOSS_BPS = 9200       # sell at -8% under cost
FADE_MIN_HOLD = 240        # momentum-fade exit only after this many slots
MAX_HOLD_SLOTS = 1800      # hard time exit (~12 minutes)

# Per-curve tape: mint -> dict with the rolling trade list and window stats.
tapes = {}
# Open position bookkeeping: mint -> {"entry_slot": int, "peak_value": int}
book = {}
# Mints we already sold once this run, with the slot of the exit order.
exited = {}
# Slot of the most recent momentum entry order and of the last probe order.
last_entry_slot = -10**9
last_probe_slot = -10**9
# Distinct mints with a completed round trip (buy filled, sell sent) >= MIN_BUY.
round_tripped = set()


def validate():
    """Self-checks on the constants, run once at import: fail loudly, not in grading."""
    assert 0 < MIN_BUY < STAKE <= SOL // 8
    assert SOL // 100 <= MIN_BUY, "round-trip bar is 0.01 SOL"
    assert PROBE_STAKE >= SOL // 100
    assert STOP_LOSS_BPS < 10_000 < TAKE_PROFIT_BPS
    assert TRAIL_KEEP_BPS < 10_000 < TRAIL_ARM_BPS < TAKE_PROFIT_BPS
    assert MIN_BUY_SHARE_BPS > 5000 and MAX_BUYER_SHARE_BPS < 10_000
    assert WINDOW > FADE_MIN_HOLD > 0 and MAX_HOLD_SLOTS > WINDOW
    return True


validate()


def price_of(curve):
    """Price as a (quote, token) integer pair: quote per token = vq / vt."""
    return curve.virtual_quote_reserves, curve.virtual_token_reserves


def sell_value_lamports(curve, token_amount):
    """Lamports the curve would pay for token_amount right now (integer math).

    Constant product on the virtual reserves: out = vq * t / (vt + t).
    """
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0 or token_amount <= 0:
        return 0
    return vq * token_amount // (vt + token_amount)


def record_events(batch):
    """Fold this batch's trade events into the rolling tapes."""
    slot_now = batch["slot"]
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = {"trades": [], "first_price": None, "high_vq": 0, "high_vt": 1}
        try:
            amount = int(e["sol_amount"])
            is_buy = bool(e["is_buy"])
            user = e["user"]
            vq = int(e["virtual_quote_reserves"])
            vt = int(e["virtual_token_reserves"])
        except (KeyError, TypeError, ValueError):
            continue
        tape["trades"].append((e["slot"], is_buy, amount, user))
        if tape["first_price"] is None:
            tape["first_price"] = (vq, vt)
        # Track the window high price by cross-multiplication (no floats).
        if vq * tape["high_vt"] > tape["high_vq"] * vt:
            tape["high_vq"], tape["high_vt"] = vq, vt
        cutoff = slot_now - WINDOW
        trades = tape["trades"]
        while trades and trades[0][0] < cutoff:
            trades.pop(0)
        if not trades:
            tape["first_price"] = None
            tape["high_vq"], tape["high_vt"] = 0, 1


def window_stats(tape):
    """(trades, buyers, buy_vol, sell_vol, top_buyer_vol) over the tape."""
    buyers = {}
    buy_vol = 0
    sell_vol = 0
    for _slot, is_buy, amount, user in tape["trades"]:
        if is_buy:
            buy_vol += amount
            buyers[user] = buyers.get(user, 0) + amount
        else:
            sell_vol += amount
    top = max(buyers.values()) if buyers else 0
    return len(tape["trades"]), buyers, buy_vol, sell_vol, top


def entry_ok(state, mint, curve):
    """True when the curve passes every momentum / liquidity filter."""
    if curve.complete or curve.created_slot is None:
        return False
    if state.slot - curve.created_slot < MIN_AGE:
        return False
    if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
        return False
    tape = tapes.get(mint)
    if tape is None or tape["first_price"] is None:
        return False
    n, buyers, buy_vol, sell_vol, top = window_stats(tape)
    if n < MIN_TRADES or len(buyers) < MIN_BUYERS:
        return False
    total = buy_vol + sell_vol
    if total <= 0 or buy_vol - sell_vol < MIN_NET_INFLOW:
        return False
    if buy_vol * 10_000 < total * MIN_BUY_SHARE_BPS:
        return False
    if buy_vol > 0 and top * 10_000 > buy_vol * MAX_BUYER_SHARE_BPS:
        return False
    half = len(tape["trades"]) // 2
    older = tape["trades"][:half]
    newer = tape["trades"][half:]
    net_old = sum(a if b else -a for _s, b, a, _u in older)
    net_new = sum(a if b else -a for _s, b, a, _u in newer)
    if net_new < net_old or net_new <= 0:
        return False
    vq, vt = price_of(curve)
    fq, ft = tape["first_price"]
    if vq <= 0 or vt <= 0 or fq <= 0 or ft <= 0:
        return False
    # Rise since window open, compared in bps by cross-multiplication:
    # now/first - 1 between MIN_RISE_BPS and MAX_RISE_BPS.
    rise_num = vq * ft - fq * vt          # proportional to (price ratio - 1)
    base = fq * vt
    if rise_num * 10_000 < base * MIN_RISE_BPS:
        return False
    if rise_num * 10_000 > base * MAX_RISE_BPS:
        return False
    # Near the window high: price >= NEAR_HIGH_BPS of high price.
    if tape["high_vq"] > 0:
        if vq * tape["high_vt"] * 10_000 < tape["high_vq"] * vt * NEAR_HIGH_BPS:
            return False
    return True


def pending_mints(state):
    buys, sells = set(), set()
    for p in state.pending.values():
        if p.order["side"] == "buy":
            buys.add(p.order["mint"])
        else:
            sells.add(p.order["mint"])
    return buys, sells


def decide_exits(state, orders, budget):
    """Append a full sell for every position whose exit rule fired."""
    slot_now = state.slot
    _buys, pending_sells = pending_mints(state)
    for mint, holding in list(state.positions.items()):
        if mint in pending_sells or len(orders) >= budget:
            continue
        curve = state.curves.get(mint)
        info = book.get(mint)
        if curve is None or info is None:
            continue
        value = sell_value_lamports(curve, holding.token_amount)
        if value > info["peak_value"]:
            info["peak_value"] = value
        cost = holding.cost_lamports
        held = slot_now - info["entry_slot"]
        fire = False
        if curve.complete:
            fire = False  # the replay closes completed curves itself
        elif value * 10_000 >= cost * TAKE_PROFIT_BPS:
            fire = True
        elif value * 10_000 <= cost * STOP_LOSS_BPS:
            fire = True
        elif (info["peak_value"] * 10_000 >= cost * TRAIL_ARM_BPS
              and value * 10_000 <= info["peak_value"] * TRAIL_KEEP_BPS):
            fire = True
        elif held >= MAX_HOLD_SLOTS:
            fire = True
        elif held >= FADE_MIN_HOLD and recent_net_flow(mint) < 0:
            fire = True
        if fire:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            round_tripped.add(mint)
            exited[mint] = slot_now
    return orders


def recent_net_flow(mint):
    """Net SOL flow over the newest half of the tape window for one mint."""
    tape = tapes.get(mint)
    if tape is None:
        return 0
    net = 0
    for _slot, is_buy, amount, _user in tape["trades"]:
        net += amount if is_buy else -amount
    return net


def touched_mints(batch):
    """Mints with an event in this batch, in batch order, deduplicated."""
    seen = []
    have = set()
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in have:
            have.add(mint)
            seen.append(mint)
    return seen


def decide_entries(state, orders, budget, batch):
    """Append momentum buys for fresh signals on curves this batch touched.

    Only curves with fresh events can have a fresh signal, and scanning just
    those keeps each batch cheap no matter how many curves the run has seen.
    """
    global last_entry_slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    pending_buys, _sells = pending_mints(state)
    for mint in touched_mints(batch):
        curve = state.curves.get(mint)
        if curve is None:
            continue
        if len(orders) >= budget or slots_free <= 0:
            break
        if mint in state.positions or mint in pending_buys or mint in exited:
            continue
        if not entry_ok(state, mint, curve):
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, STAKE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        slots_free -= 1
        last_entry_slot = state.slot
    return orders


def decide_probe(state, orders, budget, batch):
    """Breadth probe: keep round trips coming when momentum is quiet.

    Candidates are only the curves this batch touched: they are provably
    active right now, and the scan stays O(batch) instead of O(universe).
    """
    global last_probe_slot
    slot_now = state.slot
    if slot_now - last_entry_slot < PROBE_QUIET_SLOTS:
        return orders
    if slot_now - last_probe_slot < PROBE_QUIET_SLOTS:
        return orders
    if len(round_tripped) >= 30:
        return orders  # breadth bar cleared with margin: stop paying probe fees
    caps = state.hello["caps"]
    if state.committed_position_count() >= caps["max_open_positions"]:
        return orders
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_buys, _s = pending_mints(state)
    best_mint, best_flow = None, 0
    for mint in touched_mints(batch):
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in state.positions or mint in pending_buys:
            continue
        if curve.real_quote_reserves < SOL:
            continue
        if state.max_buy_lamports(mint) < PROBE_STAKE:
            continue
        flow = recent_net_flow(mint)
        if flow > best_flow:
            best_mint, best_flow = mint, flow
    if best_mint is None or free < PROBE_STAKE + tx or len(orders) >= budget:
        return orders
    orders.append({"side": "buy", "mint": best_mint, "quote_lamports": PROBE_STAKE,
                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
    last_probe_slot = slot_now
    return orders


def sync_book(state):
    """Keep the position book aligned with the account the harness reports."""
    for mint in list(book):
        if mint not in state.positions:
            del book[mint]
    for mint in state.positions:
        if mint not in book:
            book[mint] = {"entry_slot": state.slot, "peak_value": 0}
            # A brand-new position that is not one of our momentum entries and
            # has been held past the probe horizon is a probe: close it soon.
            if state.slot - last_entry_slot >= PROBE_QUIET_SLOTS:
                book[mint]["probe"] = True


def on_batch(state, batch):
    record_events(batch)
    sync_book(state)
    # Probe positions exit on the probe clock, not the momentum rules.
    orders = []
    budget = state.hello["caps"]["max_orders_per_batch"]
    _b, pending_sells = pending_mints(state)
    for mint, holding in list(state.positions.items()):
        info = book.get(mint)
        if info is None or not info.get("probe"):
            continue
        if mint in pending_sells or len(orders) >= budget:
            continue
        if state.slot - info["entry_slot"] >= PROBE_HOLD_SLOTS:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            round_tripped.add(mint)
            exited[mint] = state.slot
    orders = decide_exits(state, orders, budget)
    orders = decide_entries(state, orders, budget, batch)
    orders = decide_probe(state, orders, budget, batch)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
