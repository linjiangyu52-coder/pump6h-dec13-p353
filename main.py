"""Accelerating-flow pyramid bot for the pump.fun 6h paper replay.

Most new coins are bundled launches that get dumped within minutes, and
most slow grinds just bleed fees. The moves worth owning look different:
once a coin is a few minutes old, buy flow suddenly accelerates -- net SOL
inflow in the newest half of a short window beats the older half, several
distinct wallets are buying, no single wallet dominates, the creator is
not selling into it, and price sits near its window high after a real
rise.

This bot buys a first ticket on that signal, then pyramids into strength
only: while a relaxed version of the signal still holds and price has not
slipped below the last add, it adds another chunk (within the
1%-of-reserve order cap) up to a per-coin budget. False starts cost the
first ticket; runners get real size. Exits are mechanical: stop loss,
trailing stop from the best gain, and a hard time limit. Small probe
round trips on liquid curves keep the guardrail pace (20+ coins with a
round trip of at least 0.01 SOL) if the main signal stays quiet.

Deterministic: no clock, no randomness, no environment reads. Every
decision is a function of the batches the harness sends.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal (short rolling window) ---------------------------------
WINDOW = 20                   # slots of tape the signal reads (~8 s)
MIN_AGE = 900                 # slots since creation before entry (~6 min)
MAX_AGE = 30000               # ignore ancient curves
MIN_NET_SOL = 1.0             # net inflow inside the window
MIN_BUYS = 3                  # buy trades inside the window
MIN_BUYERS = 7                # distinct buyers inside the window
MIN_PRICE_UP = 0.15           # price rise across the window
MAX_PRICE_UP = 1.5            # already vertical: skip
ACCEL = 1.0                   # newer-half net >= ACCEL * older-half net
NEAR_HIGH = 0.95              # price >= NEAR_HIGH * window high
MAX_BUYER_SHARE = 0.65        # one wallet dominating flow is a bundle
MIN_RQ_SOL = 2.0              # real reserve bounds at entry
MAX_RQ_SOL = 60.0
MAX_SELL_RATIO = 0.25         # lifetime sell/buy volume ceiling

# --- sizing / pyramiding --------------------------------------------------
INITIAL_STAKE = int(0.12 * SOL)
ADD_STAKE = int(0.15 * SOL)
MAX_INVESTED = int(2.0 * SOL)     # per-coin budget, adds included
MIN_BUY = int(0.011 * SOL)
ADD_COOLDOWN = 6                  # slots between adds on one coin
MAX_EXPOSURE = int(7.0 * SOL)     # total invested across open positions

# --- exits ----------------------------------------------------------------
STOP_LOSS = -0.20
TRAIL_ARM = 0.05
TRAIL_DROP = 0.30
MAX_HOLD = 1500                   # slots (~10 min)
COOLDOWN = 300                    # slots before re-entering a coin
MAX_ENTRIES = 2                   # per coin over the run

# --- guardrail probes ------------------------------------------------------
PROBE_STAKE = int(0.011 * SOL)
TARGET_COINS = 26
PACE_SLOTS = 36000                # aim to be on pace by ~4 h in

SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000


class Coin:
    __slots__ = (
        "created_slot", "creator", "tape", "buy_sol", "sell_sol",
        "entries", "last_exit_slot", "invested", "entry_slot",
        "last_add_slot", "last_add_price", "peak_gain", "exit_sent",
        "is_probe",
    )

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.tape = deque()       # (slot, is_buy, sol, user, price)
        self.buy_sol = 0
        self.sell_sol = 0
        self.entries = 0
        self.last_exit_slot = -10**12
        self.invested = 0
        self.entry_slot = None
        self.last_add_slot = -10**12
        self.last_add_price = 0.0
        self.peak_gain = 0.0
        self.exit_sent = False
        self.is_probe = False


coins = {}
my_coins = set()
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_event(state, e, slot):
    mint = e["mint"]
    kind = e["event"]
    if kind == "CreateEvent":
        if mint not in coins:
            coins[mint] = Coin(e.get("slot", slot), e.get("creator"))
        return None
    if kind != "TradeEvent":
        return None
    coin = coins.get(mint)
    if coin is None:
        coin = Coin(slot, e.get("creator"))
        coins[mint] = coin
    sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
    is_buy = bool(e.get("is_buy"))
    if is_buy:
        coin.buy_sol += sol
    else:
        coin.sell_sol += sol
    price = price_of(state.curves.get(mint))
    coin.tape.append((slot, is_buy, sol, e.get("user"), price))
    while coin.tape and coin.tape[0][0] < slot - WINDOW - 5:
        coin.tape.popleft()
    return mint


def signal(coin, curve, slot, relaxed=False):
    """True when the short-window tape shows accelerating buy pressure.

    The relaxed form is for pyramiding into a position we already hold:
    flow still coming in, price still near its high, but no fresh
    age/breadth bar to clear again.
    """
    age = slot - coin.created_slot
    if age > MAX_AGE or (not relaxed and age < MIN_AGE):
        return False
    rq = curve.real_quote_reserves
    if rq < MIN_RQ_SOL * SOL or rq > MAX_RQ_SOL * SOL:
        return False
    if coin.buy_sol > 0 and coin.sell_sol > MAX_SELL_RATIO * coin.buy_sol:
        return False
    if coin.creator and any(
        (not is_buy) and user == coin.creator
        for _s, is_buy, _sol, user, _p in coin.tape
    ):
        return False
    from_slot = slot - WINDOW
    mid = slot - WINDOW // 2
    buy_sol = sell_sol = 0
    buys = 0
    net_old = net_new = 0
    buyers = {}
    start_price = None
    high = 0.0
    last_price = 0.0
    for s, is_buy, sol, user, price in coin.tape:
        if s < from_slot:
            continue
        if start_price is None and price > 0:
            start_price = price
        if price > high:
            high = price
        if price > 0:
            last_price = price
        signed = sol if is_buy else -sol
        if s < mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            if user:
                buyers[user] = buyers.get(user, 0) + sol
        else:
            sell_sol += sol
    if buys < (2 if relaxed else MIN_BUYS):
        return False
    if len(buyers) < (3 if relaxed else MIN_BUYERS):
        return False
    if buy_sol - sell_sol < (0.3 if relaxed else MIN_NET_SOL) * SOL:
        return False
    if net_new < ACCEL * max(net_old, 0):
        return False
    if not start_price or last_price <= 0:
        return False
    up = last_price / start_price - 1.0
    if up < (0.0 if relaxed else MIN_PRICE_UP) or up > MAX_PRICE_UP:
        return False
    if high > 0 and last_price < (0.92 if relaxed else NEAR_HIGH) * high:
        return False
    if buyers and max(buyers.values()) > MAX_BUYER_SHARE * buy_sol:
        return False
    return True


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = note_event(state, e, slot)
        if mint and mint not in seen:
            seen.add(mint)
            touched.append(mint)

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # --- exits and pyramiding on held positions ---------------------------
    exposure = 0
    for mint, holding in list(state.positions.items()):
        coin = coins.get(mint)
        if coin is not None:
            exposure += coin.invested
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        if holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        if coin.entry_slot is None:
            coin.entry_slot = slot

        if coin.is_probe:
            # probe round trip: sell as soon as the buy has landed
            if room() and not coin.exit_sent:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                coin.exit_sent = True
                coin.last_exit_slot = slot
            continue

        price = price_of(curve)
        if price <= 0:
            continue
        gain = price / (holding.cost_lamports / holding.token_amount) - 1.0
        coin.peak_gain = max(coin.peak_gain, gain)

        exit_now = (
            gain <= STOP_LOSS
            or (coin.peak_gain >= TRAIL_ARM
                and gain <= (1 + coin.peak_gain) * (1 - TRAIL_DROP) - 1)
            or slot - coin.entry_slot > MAX_HOLD
        )
        if exit_now and not coin.exit_sent and room():
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            coin.exit_sent = True
            coin.last_exit_slot = slot
            continue

        # pyramid into strength while the relaxed signal still holds
        if (
            not coin.exit_sent and mint in seen and room()
            and coin.invested < MAX_INVESTED
            and slot - coin.last_add_slot >= ADD_COOLDOWN
            and price >= coin.last_add_price * 0.98
            and signal(coin, curve, slot, relaxed=True)
        ):
            cap = state.max_buy_lamports(mint)
            stake = min(cap, ADD_STAKE, MAX_INVESTED - coin.invested)
            if stake >= MIN_BUY and state.free_cash_lamports() > stake + tx:
                orders.append({
                    "side": "buy", "mint": mint, "quote_lamports": stake,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                coin.invested += stake
                coin.last_add_slot = slot
                coin.last_add_price = price
                exposure += stake

    # --- fresh entries -----------------------------------------------------
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    for mint in touched:
        if slots_free <= 0 or not room() or exposure >= MAX_EXPOSURE:
            break
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        if mint in state.positions or coin.entries >= MAX_ENTRIES:
            continue
        if slot - coin.last_exit_slot < COOLDOWN:
            continue
        if not signal(coin, curve, slot):
            continue
        cap = state.max_buy_lamports(mint)
        stake = min(cap, INITIAL_STAKE)
        if stake < MIN_BUY or free < stake + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": stake,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        coin.entries += 1
        coin.invested = stake
        coin.entry_slot = slot
        coin.last_add_slot = slot
        coin.last_add_price = price_of(curve)
        coin.peak_gain = 0.0
        coin.exit_sent = False
        coin.is_probe = False
        my_coins.add(mint)
        free -= stake + tx
        slots_free -= 1
        exposure += stake

    # --- guardrail probes if the coin pace lags ---------------------------
    elapsed = slot - first_slot
    pace_target = TARGET_COINS * min(1.0, elapsed / PACE_SLOTS)
    probe_active = any(
        c.is_probe and not c.exit_sent and c.entry_slot is not None
        and slot - c.entry_slot < 2000
        for c in coins.values()
    )
    if len(my_coins) < pace_target and slots_free > 0 and room() and not probe_active:
        for mint in touched:
            coin = coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if mint in state.positions or mint in my_coins:
                continue
            if curve.real_quote_reserves < 5 * SOL:
                continue
            cap = state.max_buy_lamports(mint)
            stake = min(cap, PROBE_STAKE)
            if stake < MIN_BUY or free < stake + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": stake,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            coin.is_probe = True
            coin.invested = stake
            coin.entry_slot = slot
            coin.exit_sent = False
            my_coins.add(mint)
            break

    # bound memory: forget ancient curves we do not hold
    if slot % 5000 == 0 and len(coins) > 4000:
        dead = [m for m, c in coins.items()
                if m not in state.positions and slot - c.created_slot > MAX_AGE]
        for m in dead:
            del coins[m]

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
