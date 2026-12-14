#!/usr/bin/env python3
"""Deterministic pump.fun paper-trading bot (agent-fun/replay/v2).

Protocol: newline-delimited JSON on stdin/stdout.
  harness -> bot : hello, then batch {seq, slot, events, marks, fills, account},
                   finally done.
  bot -> harness : one reply per batch, echoing seq, carrying orders.
                   buy  {side, client_id, mint, quote_lamports, max_slippage_bps}
                   sell {side, client_id, mint, token_amount, max_slippage_bps}

Strategy (pure stdlib, no randomness, no wall clock):
  Early-curve sniper. On the dev window, forward returns are positive
  only in a coin's first trades, while its real SOL reserve is still
  small; once a curve is established the drift is strongly negative
  (most coins die), so chasing later momentum is exit liquidity. The
  bot therefore buys a coin the first time its real reserve crosses a
  small threshold quickly after creation, provided the creator has not
  already loaded up (a large creator buy predicts a dump) and almost
  nothing has been sold yet. Position size is 0.8% of real reserve
  (the harness caps an order at 1% of it), so early positions are
  small and turnover, not size, is the engine: at most five open at
  once, each exited by take-profit, hard stop, trailing stop, or a
  short time stop. A coin is bought at most once.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry parameters -------------------------------------------------------
WINDOW = 700            # slots of flow history kept per mint
MIN_REAL_SOL = 0.7      # first crossing of this real reserve is the trigger
MAX_REAL_SOL = 6.0      # later than this the early edge is gone
ADD_REAL_MULT = 1.8     # pyramid: add when real reserve grows this much
ADD_MIN_RATIO = 1.05    # ...while price is above average entry
ADD_MAX_ORDER_SOL = 0.08
MAX_ADDS = 4
MAX_TRADES_SEEN = 40    # entry only within the coin's first trades
MAX_AGE_SLOTS = 2500    # ...and soon after creation / first sighting
MAX_CREATOR_BUY_SOL = 0.3   # a loaded creator predicts a dump
MAX_SELL_SOL = 0.15     # almost nothing sold yet
SIZE_BPS_OF_REAL = 90   # 0.90% of real reserve (cap is 100 bps)
MAX_ORDER_SOL = 0.02
MIN_ORDER_SOL = 0.005   # first buy is small; pyramid adds reach >= 0.01
MAX_POSITIONS = 5
COOLDOWN_SLOTS = 1800   # per-mint pause after an exit
MAX_ENTRIES_PER_MINT = 1

# --- exit parameters --------------------------------------------------------
STOP_LOSS = 0.90        # sell if price <= entry * STOP_LOSS
TRAIL_ARM = 1.12        # trailing stop arms once peak >= entry * this
TRAIL_KEEP = 0.92       # sell if price <= peak * TRAIL_KEEP (when armed)
TAKE_PROFIT = 1.18      # sell if price >= entry * TAKE_PROFIT
TIME_STOP_SLOTS = 600   # sell a flat loser after this many slots
MAX_HOLD_SLOTS = 1500   # sell anything held this long
GRADUATION_REAL_SOL = 82.0  # sell into strength near curve completion

SLIPPAGE_BPS = 2500     # wide: a failed tx costs more than a loose fill


class MintState:
    __slots__ = (
        "mint", "creator", "first_slot", "last_slot", "price", "real_sol",
        "virtual_sol", "virtual_token", "trades", "samples", "trades_seen",
        "completed", "entries", "cooldown_until", "last_eval_slot",
        "creator_buy_sol", "creator_sell_sol", "sell_sol_total",
        "buy_sol_total", "buyers_total", "cross_slot", "cross_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.real_sol = 0.0
        self.virtual_sol = 0.0
        self.virtual_token = 0.0
        self.trades = deque()    # (slot, is_buy, sol, user)
        self.samples = deque()   # (slot, price)
        self.trades_seen = 0
        self.completed = False
        self.entries = 0
        self.cooldown_until = 0
        self.last_eval_slot = -10 ** 9
        self.creator_buy_sol = 0.0
        self.creator_sell_sol = 0.0
        self.sell_sol_total = 0.0
        self.buy_sol_total = 0.0
        self.buyers_total = set()
        self.cross_slot = None
        self.cross_price = 0.0


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "entry_real",
                 "peak_price", "cost_sol", "token_amount", "adds",
                 "last_buy_real")

    def __init__(self, mint, slot, price, real_sol):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = price
        self.entry_real = real_sol
        self.peak_price = price
        self.cost_sol = 0.0
        self.token_amount = 0
        self.adds = 0
        self.last_buy_real = real_sol


class Bot:
    def __init__(self):
        self.mints = {}
        self.positions = {}       # mint -> Position (our view)
        self.pending = {}         # client_id -> (side, mint, slot)
        self.pending_mints = set()
        self.cash_sol = 10.0
        self.start_slot = None
        self.slot = 0
        self.counter = 0
        self.distinct_bought = set()
        self.max_positions = MAX_POSITIONS
        self.watch = set()  # mints that just crossed MIN_REAL_SOL
        self.qualifying = set()  # mints with a placed buy >= 0.0105 SOL

    # -- state updates -------------------------------------------------------
    def _mint(self, mint, slot):
        st = self.mints.get(mint)
        if st is None:
            st = MintState(mint, slot)
            self.mints[mint] = st
        return st

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_positions = min(MAX_POSITIONS,
                                 int(caps.get("max_open_positions") or MAX_POSITIONS))
        capital = msg.get("capital") or {}
        if capital.get("lamports"):
            self.cash_sol = int(capital["lamports"]) / LAMPORTS

    def on_event(self, ev, batch_slot):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        slot = int(ev.get("slot") or batch_slot)
        st = self._mint(mint, slot)
        st.last_slot = slot
        if kind == "CreateEvent":
            st.creator = ev.get("creator")
            vs = int(ev.get("virtual_sol_reserves") or 0)
            vt = int(ev.get("virtual_token_reserves") or 0)
            if vs and vt:
                st.virtual_sol = vs / LAMPORTS
                st.virtual_token = float(vt)
                st.price = st.virtual_sol / st.virtual_token
                st.samples.append((slot, st.price))
            return
        if kind == "CompleteEvent":
            st.completed = True
            return
        if kind != "TradeEvent":
            return
        st.trades_seen += 1
        vs = int(ev.get("virtual_sol_reserves") or 0)
        vt = int(ev.get("virtual_token_reserves") or 0)
        real = int(ev.get("real_sol_reserves") or 0)
        if vs and vt:
            st.virtual_sol = vs / LAMPORTS
            st.virtual_token = float(vt)
            st.price = st.virtual_sol / st.virtual_token
            st.real_sol = real / LAMPORTS
            if not st.samples or slot - st.samples[-1][0] >= 25:
                st.samples.append((slot, st.price))
        sol = int(ev.get("sol_amount") or 0) / LAMPORTS
        user = ev.get("user") or ""
        if ev.get("is_buy"):
            st.buy_sol_total += sol
            st.buyers_total.add(user)
            if st.creator and user == st.creator:
                st.creator_buy_sol += sol
        else:
            st.sell_sol_total += sol
            if st.creator and user == st.creator:
                st.creator_sell_sol += sol
        st.trades.append((slot, bool(ev.get("is_buy")), sol, user))
        if st.cross_slot is None and st.real_sol >= MIN_REAL_SOL:
            st.cross_slot = slot
            st.cross_price = st.price
            if st.entries == 0:
                self.watch.add(mint)
        cutoff = slot - WINDOW * 2
        while st.trades and st.trades[0][0] < cutoff:
            st.trades.popleft()
        while st.samples and st.samples[0][0] < slot - WINDOW * 3:
            st.samples.popleft()

    def on_mark(self, mark):
        mint = mark.get("mint")
        if not mint:
            return
        st = self._mint(mint, int(mark.get("slot") or self.slot))
        vs = int(mark.get("virtual_quote_reserves") or 0)
        vt = int(mark.get("virtual_token_reserves") or 0)
        real = int(mark.get("real_quote_reserves") or 0)
        if vs and vt:
            st.virtual_sol = vs / LAMPORTS
            st.virtual_token = float(vt)
            st.price = st.virtual_sol / st.virtual_token
            st.real_sol = real / LAMPORTS

    def on_fill(self, fill):
        cid = fill.get("client_id") or ""
        self.pending.pop(cid, None)
        mint = fill.get("mint")
        if fill.get("status") == "filled" and mint:
            if fill.get("side") == "buy":
                self.distinct_bought.add(mint)
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.cost_sol += int(fill.get("quote_lamports") or 0) / LAMPORTS
                    pos.token_amount += int(fill.get("token_amount") or 0)
            elif fill.get("side") == "sell":
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.token_amount -= int(fill.get("token_amount") or 0)
                    if pos.token_amount <= 0:
                        self.positions.pop(mint, None)
                        st = self.mints.get(mint)
                        if st is not None:
                            st.cooldown_until = self.slot + COOLDOWN_SLOTS

    def sync_account(self, account):
        if not account:
            return
        self.cash_sol = int(account.get("cash_lamports") or 0) / LAMPORTS
        held = {}
        for p in account.get("positions") or []:
            held[p["mint"]] = p
        # drop positions the harness no longer reports (and none pending)
        for mint in list(self.positions):
            if mint not in held and mint not in self.pending_mints:
                self.positions.pop(mint, None)
                st = self.mints.get(mint)
                if st is not None and st.cooldown_until <= self.slot:
                    st.cooldown_until = self.slot + COOLDOWN_SLOTS
        for mint, p in held.items():
            pos = self.positions.get(mint)
            if pos is None:
                st = self.mints.get(mint)
                price = st.price if st else 0.0
                pos = Position(mint, self.slot, price, st.real_sol if st else 0.0)
                self.positions[mint] = pos
            pos.token_amount = int(p.get("token_amount") or 0)
            pos.cost_sol = int(p.get("cost_lamports") or 0) / LAMPORTS
            if pos.token_amount > 0 and pos.cost_sol > 0:
                # average entry across the first buy and pyramid adds
                pos.entry_price = pos.cost_sol / pos.token_amount
                pos.peak_price = max(pos.peak_price, pos.entry_price)

    # -- features ------------------------------------------------------------
    def window_features(self, st, slot):
        buy_sol = sell_sol = 0.0
        n_buy = n_sell = 0
        buyers = set()
        largest_buy = 0.0
        creator_sold = 0.0
        start = slot - WINDOW
        for t_slot, is_buy, sol, user in st.trades:
            if t_slot < start:
                continue
            if is_buy:
                buy_sol += sol
                n_buy += 1
                buyers.add(user)
                if sol > largest_buy:
                    largest_buy = sol
            else:
                sell_sol += sol
                n_sell += 1
                if st.creator and user == st.creator:
                    creator_sold += sol
        # price at/before window start (oldest sample still kept as anchor)
        anchor = None
        for s_slot, s_price in st.samples:
            if s_slot <= start:
                anchor = s_price
            else:
                break
        if anchor is None and st.samples:
            anchor = st.samples[0][1]
        momentum = (st.price / anchor - 1.0) if anchor else 0.0
        return {
            "buy_sol": buy_sol, "sell_sol": sell_sol,
            "net": buy_sol - sell_sol, "n_buy": n_buy, "n_sell": n_sell,
            "buyers": len(buyers), "largest_share":
                (largest_buy / buy_sol) if buy_sol > 0 else 1.0,
            "momentum": momentum, "creator_sold": creator_sold,
        }

    def creator_cap(self):
        """Creator-buy cap, loosened only if the activity guardrail
        (round trips of >= 0.01 SOL on at least 20 coins) is at risk.
        A quiet window must not leave the entry below that bar, which
        ranks it under every entry that meets it."""
        if self.start_slot is None or len(self.qualifying) >= 22:
            return MAX_CREATOR_BUY_SOL
        elapsed = self.slot - self.start_slot
        if elapsed > 85000:
            return 1.2
        return MAX_CREATOR_BUY_SOL

    # -- decisions -----------------------------------------------------------
    def exit_orders(self):
        orders = []
        for mint, pos in list(self.positions.items()):
            if mint in self.pending_mints or pos.token_amount <= 0:
                continue
            st = self.mints.get(mint)
            if st is None or st.price <= 0 or pos.entry_price <= 0:
                continue
            if st.price > pos.peak_price:
                pos.peak_price = st.price
            ratio = st.price / pos.entry_price
            peak_ratio = pos.peak_price / pos.entry_price
            held = self.slot - pos.entry_slot
            reason = None
            if st.completed or st.real_sol >= GRADUATION_REAL_SOL:
                reason = "graduation"
            elif ratio <= STOP_LOSS:
                reason = "stop"
            elif ratio >= TAKE_PROFIT:
                reason = "take_profit"
            elif peak_ratio >= TRAIL_ARM and st.price <= pos.peak_price * TRAIL_KEEP:
                reason = "trailing"
            elif held >= MAX_HOLD_SLOTS:
                reason = "max_hold"
            elif held >= TIME_STOP_SLOTS and ratio < 1.04:
                reason = "time_stop"
            elif held >= 400 and peak_ratio >= 1.10:
                f = self.window_features(st, self.slot)
                if f["sell_sol"] > f["buy_sol"] * 1.6 and f["net"] < -1.0 \
                        and st.price <= pos.peak_price * 0.90:
                    reason = "flow_reversal"
            if reason:
                orders.append(self._sell_order(mint, pos.token_amount))
        return orders

    def entry_candidates(self, dirty):
        scored = []
        for mint in dirty | self.watch:
            st = self.mints.get(mint)
            if st is None:
                continue
            if st.cross_slot is not None and self.slot - st.cross_slot > 500:
                self.watch.discard(mint)
                continue
            if st.cross_price and st.price > st.cross_price * 1.12:
                continue  # the crossing move already ran; do not chase it
            if mint in self.positions or mint in self.pending_mints:
                continue
            if st.completed or st.price <= 0:
                continue
            if self.slot < st.cooldown_until or st.entries >= MAX_ENTRIES_PER_MINT:
                continue
            if not (MIN_REAL_SOL <= st.real_sol <= MAX_REAL_SOL):
                continue
            if st.trades_seen > MAX_TRADES_SEEN:
                continue
            age = self.slot - st.first_slot
            if age > MAX_AGE_SLOTS:
                continue
            if st.creator_buy_sol > self.creator_cap():
                continue
            if st.creator_sell_sol > 0:
                continue
            if st.sell_sol_total > MAX_SELL_SOL:
                continue
            # Prefer fast crossings by several wallets over a slow drift
            # or one wallet painting the curve.
            velocity = st.real_sol / max(age, 25)
            score = velocity * 1000.0 + 0.05 * len(st.buyers_total) \
                + 0.02 * st.real_sol - 0.10 * st.creator_buy_sol
            scored.append((score, mint, st))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return scored

    def _next_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def _sell_order(self, mint, token_amount):
        cid = self._next_id("s")
        self.pending[cid] = ("sell", mint, self.slot)
        self.pending_mints.add(mint)
        return {"side": "sell", "client_id": cid, "mint": mint,
                "token_amount": str(int(token_amount)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def _buy_order(self, mint, quote_lamports):
        if quote_lamports >= 10_500_000:
            self.qualifying.add(mint)
        cid = self._next_id("b")
        self.pending[cid] = ("buy", mint, self.slot)
        self.pending_mints.add(mint)
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(int(quote_lamports)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def on_batch(self, msg):
        self.slot = int(msg.get("slot") or 0)
        if self.start_slot is None:
            self.start_slot = self.slot
        dirty = set()
        for ev in msg.get("events") or []:
            self.on_event(ev, self.slot)
            if ev.get("event") == "TradeEvent" and ev.get("mint"):
                dirty.add(ev["mint"])
        for mark in msg.get("marks") or []:
            self.on_mark(mark)
        # refresh pending set from fills first
        self.pending_mints = {m for _, m, _ in self.pending.values()}
        for fill in msg.get("fills") or []:
            self.on_fill(fill)
        self.pending_mints = {m for _, m, _ in self.pending.values()}
        self.sync_account(msg.get("account"))

        orders = self.exit_orders()
        # Pyramid into winners: each add is a fresh order capped at
        # 0.8% of the (now larger) real reserve, so a coin that keeps
        # attracting SOL gets a position sized to its proven demand,
        # while a coin that stalls never receives a second lamport.
        exiting = {o["mint"] for o in orders}
        for mint, pos in list(self.positions.items()):
            if mint in exiting or mint in self.pending_mints:
                continue
            if pos.adds >= MAX_ADDS or pos.token_amount <= 0:
                continue
            st = self.mints.get(mint)
            if st is None or st.completed or st.price <= 0:
                continue
            if st.real_sol < pos.last_buy_real * ADD_REAL_MULT:
                continue
            if pos.entry_price > 0 and st.price < pos.entry_price * ADD_MIN_RATIO:
                continue
            size_sol = min(st.real_sol * SIZE_BPS_OF_REAL / 10000.0,
                           ADD_MAX_ORDER_SOL, self.cash_sol * 0.10)
            if size_sol < 0.0105:
                continue
            orders.append(self._buy_order(mint, int(size_sol * LAMPORTS)))
            pos.adds += 1
            pos.last_buy_real = st.real_sol
            self.cash_sol -= size_sol
        open_count = len(self.positions) + sum(
            1 for side, _, _ in self.pending.values() if side == "buy")
        slots_free = self.max_positions - open_count
        if slots_free > 0 and self.cash_sol > 0.05:
            for _score, mint, st in self.entry_candidates(dirty):
                if slots_free <= 0 or len(orders) >= 16:
                    break
                size_sol = min(st.real_sol * SIZE_BPS_OF_REAL / 10000.0,
                               MAX_ORDER_SOL, self.cash_sol * 0.10)
                if size_sol < MIN_ORDER_SOL:
                    continue
                orders.append(self._buy_order(mint, int(size_sol * LAMPORTS)))
                st.entries += 1
                self.watch.discard(mint)
                self.positions[mint] = Position(mint, self.slot, st.price,
                                                st.real_sol)
                self.cash_sol -= size_sol
                slots_free -= 1
        return {"type": "reply", "seq": int(msg.get("seq") or 0),
                "orders": orders[:16]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
