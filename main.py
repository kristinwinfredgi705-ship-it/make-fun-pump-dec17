#!/usr/bin/env python3
"""Deterministic paper-trading bot for the pumpfun-replay/v2 harness.

Protocol (agent-fun/replay/v2): newline-delimited JSON on stdin/stdout.
The harness sends one "hello" line, then a stream of "batch" lines (each
with a slot, chain events, price marks, our fills and our account), and
finally a "done" line. For every batch we answer one "reply" line that
echoes the batch seq and carries our orders for that slot.

Strategy in one paragraph: most fresh pump.fun coins die, so the bot only
takes a real position in a young coin that has already attracted broad,
buy-heavy flow and built up substantial real SOL reserves, and it leaves
quickly on a take-profit, a stop-loss, a trailing give-back, fading flow
or a time stop. Revision notes from the first dev grade: the original
50 SOL reserve floor plus a 1000-slot age cap never fired once on the
dev window (every fill was a minimum-size filler trade, and fees ate
about 4% of each filler round trip), while a looser 0.35 SOL version
lost about 0.87 SOL on the same window by buying strength at the top
with winners capped at +45%. The main lane is therefore a small,
selective lottery ticket -- 0.05 SOL, a 40 SOL reserve floor, a high
buy share, no vertical momentum, a tight stop and winners left to
run -- so one coin that keeps going can pay for the stops and the
filler fees. A separate
minimum-size "filler" lane round-trips the most liquid coins at
0.011 SOL so the guardrail of 20 distinct coins with a round trip of
at least 0.01 SOL is met even in a quiet window; ranking filler by
flow quality and holding it longer both lost more on dev than a brief
liquid round trip, because the fee drag dominates at that size. The
slot
clock is calibrated from the dev data itself (about 6.1 slots per
second), so a 6-hour window spans roughly 132000 slots, not 100000.
Everything is deterministic: no clock, no randomness, no network,
standard library only, and ties between candidates break on the mint
address.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- main-lane entry filters -------------------------------------------------
# Sizing lesson from the dev grade: a 0.35 SOL momentum position lost
# about 0.87 SOL over 16 trades -- buying strength mostly bought the
# top, and a +45% take-profit capped the few winners below the
# repeated -18% stops. The main lane is therefore a small, selective
# lottery ticket: few trades, tight stop, winners left to run, so one
# coin that keeps going can pay for the stops and the filler fees.
MAIN_MIN_REAL_SOL = 40.0        # curve already funded by real buying
MAIN_MAX_REAL_SOL = 82.0        # stay clear of the graduation edge
MAIN_MAX_AGE_SLOTS = 1500       # young coins only (about 4 minutes)
FLOW_WINDOW_SLOTS = 900         # look-back for the flow statistics
MAIN_MIN_BUYERS = 12            # distinct buyers inside the flow window
MAIN_MIN_BUY_SHARE = 0.60       # buy SOL / all traded SOL in the window
MAIN_MIN_NET_INFLOW_SOL = 3.0   # buys minus sells inside the window
MAIN_MIN_MOMENTUM = 0.05        # price gain over the momentum look-back
MAIN_MAX_MOMENTUM = 0.70        # refuse to chase a vertical blow-off
MOMENTUM_LOOKBACK_SLOTS = 450
MAIN_SIZE_SOL = 0.05            # further capped at 1% of real reserves
MAIN_MAX_POSITIONS = 2          # few concurrent lottery tickets
MAIN_COOLDOWN_SLOTS = 9000      # never re-enter a mint we already traded

# --- exits -------------------------------------------------------------------
TAKE_PROFIT = 1.50              # let a real runner pay for the stops
STOP_LOSS = -0.10               # marks gap; a tighter stop exits earlier
TRAIL_ARM = 0.80                # trailing stop arms above this return
TRAIL_GIVEBACK = 0.40           # sell after giving back this much of peak
TIME_STOP_SLOTS = 7200          # about 20 minutes without progress
TIME_STOP_MAX_RETURN = 0.0
FLOW_EXIT_SELL_SHARE = 0.65

# --- filler lane (guardrail insurance) ---------------------------------------
FILLER_SIZE_SOL = 0.011         # just above the 0.01 SOL round-trip floor
FILLER_MIN_REAL_SOL = 18.0
FILLER_MIN_RECENT_TRADES = 5
FILLER_HOLD_SLOTS = 45          # short hold: fees dominate a longer one
FILLER_TAKE = 0.03
FILLER_STOP = -0.06
FILLER_MAX_POSITIONS = 2
ROUND_TRIP_TARGET = 26          # distinct coins; guardrail asks 20

# --- window shape -------------------------------------------------------------
WINDOW_SLOTS = 132000           # 6 hours at the observed ~6.1 slots/s
NO_NEW_MAIN_AFTER = 120000
FLATTEN_AFTER = 128000

BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 3000
PENDING_EXPIRY_SLOTS = 300  # fills normally land within latency; be patient


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Rolling per-mint state built only from harness events and marks."""

    __slots__ = (
        "mint", "first_slot", "last_slot", "price", "real_sol",
        "trades", "prices", "completed",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0          # SOL per token, from virtual reserves
        self.real_sol = 0.0
        self.trades = deque()     # (slot, is_buy, sol, user)
        self.prices = deque()     # (slot, price)
        self.completed = False

    def note_price(self, slot, virtual_quote, virtual_token, real_quote):
        if virtual_token > 0 and virtual_quote > 0:
            self.price = virtual_quote / virtual_token
            if not self.prices or self.prices[-1][0] < slot:
                self.prices.append((slot, self.price))
            else:
                self.prices[-1] = (slot, self.price)
        if real_quote is not None:
            self.real_sol = real_quote / LAMPORTS
        self.last_slot = max(self.last_slot, slot)
        while self.prices and self.prices[0][0] < slot - 2400:
            self.prices.popleft()

    def note_trade(self, slot, is_buy, sol, user):
        self.trades.append((slot, is_buy, sol, user))
        self.last_slot = max(self.last_slot, slot)
        while self.trades and self.trades[0][0] < slot - FLOW_WINDOW_SLOTS:
            self.trades.popleft()

    def flow(self):
        """(distinct buyers, buy share, net inflow SOL, trade count)."""
        buyers = set()
        buy_sol = 0.0
        sell_sol = 0.0
        for _slot, is_buy, sol, user in self.trades:
            if is_buy:
                buy_sol += sol
                buyers.add(user)
            else:
                sell_sol += sol
        total = buy_sol + sell_sol
        share = buy_sol / total if total > 0 else 0.0
        return len(buyers), share, buy_sol - sell_sol, len(self.trades)

    def momentum(self, slot):
        """Price change versus the oldest mark near the look-back edge."""
        if self.price <= 0 or not self.prices:
            return None
        target = slot - MOMENTUM_LOOKBACK_SLOTS
        base = None
        for price_slot, price in self.prices:
            if price_slot <= target:
                base = price
            else:
                break
        if base is None:
            base = self.prices[0][1]
        if base <= 0:
            return None
        return self.price / base - 1.0


class Bot:
    def __init__(self):
        self.capital = 10 * LAMPORTS
        self.max_positions = 5
        self.max_orders = 16
        self.max_order_bps = 100
        self.coins = {}
        self.first_slot = None
        self.order_counter = 0
        self.pending_buys = {}    # mint -> slot the buy was sent
        self.pending_sells = {}   # mint -> slot the sell was sent
        self.entry_slot = {}      # mint -> slot its buy filled
        self.peak_value = {}      # mint -> best mark value seen (lamports)
        self.lane = {}            # mint -> "main" or "filler"
        self.traded_mints = set() # mints with a filled buy, ever
        self.main_traded = set()  # mints the main lane already took
        self.round_trips = set()  # mints with a filled buy and sell
        self.last_main_exit_slot = {}  # mint -> slot, for the cooldown

    # -- harness plumbing ------------------------------------------------------
    def on_hello(self, msg):
        self.capital = as_int(msg.get("capital", {}).get("lamports"),
                              self.capital)
        caps = msg.get("caps", {})
        self.max_positions = as_int(caps.get("max_open_positions"),
                                    self.max_positions)
        self.max_orders = as_int(caps.get("max_orders_per_batch"),
                                 self.max_orders)
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"),
                                    self.max_order_bps)

    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint, slot)
            self.coins[mint] = found
        return found

    def ingest(self, msg):
        slot = as_int(msg.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        for event in msg.get("events", []):
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            event_slot = as_int(event.get("slot"), slot)
            coin = self.coin(mint, event_slot)
            if kind == "TradeEvent":
                coin.note_price(
                    event_slot,
                    as_int(event.get("virtual_quote_reserves")
                           or event.get("virtual_sol_reserves")),
                    as_int(event.get("virtual_token_reserves")),
                    as_int(event.get("real_quote_reserves")
                           or event.get("real_sol_reserves")),
                )
                coin.note_trade(
                    event_slot,
                    bool(event.get("is_buy")),
                    as_int(event.get("sol_amount")) / LAMPORTS,
                    event.get("user", ""),
                )
            elif kind == "CreateEvent":
                coin.first_slot = min(coin.first_slot, event_slot)
                coin.note_price(
                    event_slot,
                    as_int(event.get("virtual_quote_reserves")
                           or event.get("virtual_sol_reserves")),
                    as_int(event.get("virtual_token_reserves")),
                    None,
                )
            elif kind == "CompleteEvent":
                coin.completed = True
        for mark in msg.get("marks", []):
            mint = mark.get("mint")
            if not mint:
                continue
            coin = self.coin(mint, as_int(mark.get("slot"), slot))
            coin.note_price(
                as_int(mark.get("slot"), slot),
                as_int(mark.get("virtual_quote_reserves")),
                as_int(mark.get("virtual_token_reserves")),
                as_int(mark.get("real_quote_reserves")),
            )
        for fill in msg.get("fills", []):
            self.on_fill(fill, slot)
        self.prune(slot)
        return slot

    def on_fill(self, fill, slot):
        mint = fill.get("mint")
        if not mint or fill.get("status") != "filled":
            if mint and fill.get("status") in ("rejected", "failed"):
                self.pending_buys.pop(mint, None)
                self.pending_sells.pop(mint, None)
            return
        if fill.get("side") == "buy":
            self.pending_buys.pop(mint, None)
            self.traded_mints.add(mint)
            if self.lane.get(mint) == "main":
                self.main_traded.add(mint)
            self.entry_slot.setdefault(mint, as_int(fill.get("slot"), slot))
        elif fill.get("side") == "sell":
            self.pending_sells.pop(mint, None)
            if mint in self.traded_mints:
                self.round_trips.add(mint)
            self.entry_slot.pop(mint, None)
            self.peak_value.pop(mint, None)
            if self.lane.get(mint) == "main":
                self.last_main_exit_slot[mint] = slot

    def prune(self, slot):
        stale = [mint for mint, coin in self.coins.items()
                 if slot - coin.last_slot > 9000
                 and mint not in self.entry_slot]
        for mint in stale:
            del self.coins[mint]
        for pending in (self.pending_buys, self.pending_sells):
            expired = [mint for mint, sent in pending.items()
                       if slot - sent > PENDING_EXPIRY_SLOTS]
            for mint in expired:
                del pending[mint]

    # -- order helpers ---------------------------------------------------------
    def next_client_id(self, lane):
        self.order_counter += 1
        return "%s-%d" % (lane, self.order_counter)

    def buy_order(self, mint, sol, lane, slot):
        self.pending_buys[mint] = slot
        self.lane[mint] = lane
        return {
            "side": "buy",
            "client_id": self.next_client_id(lane),
            "mint": mint,
            "quote_lamports": str(int(sol * LAMPORTS)),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def sell_order(self, mint, token_amount, slot):
        self.pending_sells[mint] = slot
        return {
            "side": "sell",
            "client_id": self.next_client_id("exit"),
            "mint": mint,
            "token_amount": str(token_amount),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    # -- decisions -------------------------------------------------------------
    def decide(self, msg):
        slot = self.ingest(msg)
        account = msg.get("account", {})
        cash = as_int(account.get("cash_lamports"), self.capital)
        positions = {}
        for pos in account.get("positions", []):
            mint = pos.get("mint")
            tokens = as_int(pos.get("token_amount"))
            if mint and tokens > 0:
                positions[mint] = (tokens, as_int(pos.get("cost_lamports")))
        elapsed = slot - (self.first_slot or slot)
        orders = []

        # 1. Exits first: they free position slots and lock in results.
        for mint in sorted(positions):
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending_sells:
                continue
            tokens, cost = positions[mint]
            coin = self.coins.get(mint)
            held = slot - self.entry_slot.get(mint, slot)
            if elapsed >= FLATTEN_AFTER:
                orders.append(self.sell_order(mint, tokens, slot))
                continue
            if coin is None or coin.price <= 0 or cost <= 0:
                continue
            value = tokens * coin.price  # lamports, at the virtual price
            ret = value / cost - 1.0
            peak = max(self.peak_value.get(mint, value), value)
            self.peak_value[mint] = peak
            if self.lane.get(mint) == "filler":
                if (held >= FILLER_HOLD_SLOTS or ret >= FILLER_TAKE
                        or ret <= FILLER_STOP):
                    orders.append(self.sell_order(mint, tokens, slot))
                continue
            _buyers, buy_share, _net, trade_count = coin.flow()
            sell_share = 1.0 - buy_share if trade_count else 0.0
            reason = (
                ret >= TAKE_PROFIT
                or ret <= STOP_LOSS
                or (peak / cost - 1.0 >= TRAIL_ARM
                    and value <= peak * (1.0 - TRAIL_GIVEBACK))
                or (held >= TIME_STOP_SLOTS and ret <= TIME_STOP_MAX_RETURN)
                or (ret > 0.10 and trade_count >= 8
                    and sell_share >= FLOW_EXIT_SELL_SHARE)
                or coin.completed
            )
            if reason:
                orders.append(self.sell_order(mint, tokens, slot))

        open_count = len(positions) + len(self.pending_buys)
        main_open = sum(1 for mint in list(positions) + list(self.pending_buys)
                        if self.lane.get(mint) == "main")
        filler_open = sum(1 for mint in list(positions)
                          + list(self.pending_buys)
                          if self.lane.get(mint) == "filler")

        # 2. Main lane: broad, buy-heavy flow into a young, funded curve.
        if elapsed < NO_NEW_MAIN_AFTER and main_open < MAIN_MAX_POSITIONS:
            candidates = []
            for mint, coin in self.coins.items():
                if (mint in positions or mint in self.pending_buys
                        or mint in self.main_traded
                        or coin.completed or coin.price <= 0):
                    continue  # one main shot per mint; filler does not block
                if slot - coin.last_slot > 200:
                    continue  # flow must be live; batches can lag events
                if not MAIN_MIN_REAL_SOL <= coin.real_sol <= MAIN_MAX_REAL_SOL:
                    continue
                if slot - coin.first_slot > MAIN_MAX_AGE_SLOTS:
                    continue
                exited = self.last_main_exit_slot.get(mint)
                if exited is not None and slot - exited < MAIN_COOLDOWN_SLOTS:
                    continue
                buyers, buy_share, net_inflow, _count = coin.flow()
                if buyers < MAIN_MIN_BUYERS:
                    continue
                if buy_share < MAIN_MIN_BUY_SHARE:
                    continue
                if net_inflow < MAIN_MIN_NET_INFLOW_SOL:
                    continue
                momentum = coin.momentum(slot)
                if momentum is None:
                    continue
                if not MAIN_MIN_MOMENTUM <= momentum <= MAIN_MAX_MOMENTUM:
                    continue
                # Rank by breadth and inflow first; momentum is only a
                # tie-breaker, because the fastest movers are usually
                # the ones about to be sold into.
                score = (buyers * buy_share * 2.0 + net_inflow
                         + min(momentum, 0.5) * 4.0
                         + coin.real_sol / 50.0)
                candidates.append((-score, mint))
            candidates.sort()
            for _neg_score, mint in candidates:
                if (len(orders) >= self.max_orders
                        or main_open >= MAIN_MAX_POSITIONS
                        or open_count >= self.max_positions):
                    break
                coin = self.coins[mint]
                cap_sol = coin.real_sol * self.max_order_bps / 10000.0
                size = min(MAIN_SIZE_SOL, cap_sol * 0.92)
                if size < 0.05 or size * LAMPORTS > cash * 0.9:
                    continue
                orders.append(self.buy_order(mint, size, "main", slot))
                cash -= int(size * LAMPORTS)
                main_open += 1
                open_count += 1

        # 3. Filler lane: keep the distinct-coin round-trip pace on target.
        covered_mints = (self.round_trips | set(positions)
                         | set(self.pending_buys))
        covered = len(covered_mints)
        pace_needed = ROUND_TRIP_TARGET * min(elapsed, WINDOW_SLOTS) \
            / WINDOW_SLOTS
        behind = covered < pace_needed + 3
        late = elapsed > WINDOW_SLOTS * 0.72
        if ((behind or late) and covered < ROUND_TRIP_TARGET
                and filler_open < FILLER_MAX_POSITIONS
                and open_count < self.max_positions
                and elapsed < FLATTEN_AFTER - 300):
            filler_candidates = []
            for mint, coin in self.coins.items():
                if (mint in positions or mint in self.pending_buys
                        or mint in self.traded_mints or coin.completed
                        or coin.price <= 0):
                    continue
                if slot - coin.last_slot > 200:
                    continue
                if coin.real_sol < FILLER_MIN_REAL_SOL:
                    continue
                _b, _s, _n, trade_count = coin.flow()
                if trade_count < FILLER_MIN_RECENT_TRADES:
                    continue
                # Dev evidence: ranking filler by flow quality and
                # holding it longer both lost more than simply taking
                # the most liquid coin for a few seconds, because at
                # 0.011 SOL the roughly 4% fee drag dominates any
                # signal. Keep the filler dumb, liquid and brief.
                filler_candidates.append((-coin.real_sol, mint))
            filler_candidates.sort()
            for _neg_real, mint in filler_candidates:
                if (len(orders) >= self.max_orders
                        or filler_open >= FILLER_MAX_POSITIONS
                        or open_count >= self.max_positions):
                    break
                if FILLER_SIZE_SOL * LAMPORTS > cash * 0.9:
                    break
                orders.append(self.buy_order(mint, FILLER_SIZE_SOL,
                                             "filler", slot))
                cash -= int(FILLER_SIZE_SOL * LAMPORTS)
                filler_open += 1
                open_count += 1
                covered += 1
                if covered >= ROUND_TRIP_TARGET:
                    break

        return {"type": "reply", "seq": as_int(msg.get("seq")),
                "orders": orders[: self.max_orders]}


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
            reply = bot.decide(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
