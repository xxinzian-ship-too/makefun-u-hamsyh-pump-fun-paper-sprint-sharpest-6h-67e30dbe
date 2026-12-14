#!/usr/bin/env python3
"""Sharp Liquidity-Momentum Bot — Pump.fun 6h Paper Sprint.

Handwritten dec14 rewrite for the agent-fun/replay/v2 protocol.
Standard library only, deterministic. Reads newline-delimited JSON
(hello, batch..., done) on stdin and writes one reply line per batch.

Idea: buy only coins that already hold real SOL in the bonding curve
and are still attracting more (liquidity plus momentum). Never chase
a fresh mint in its first slots, never buy a coin that has already
multiplied many times over. Scale into winners, exit on hard stop,
trailing stop, liquidity outflow, partial take-profit, or time stop.
Size shrinks once the book is comfortably in profit.
"""
import json
import sys

# Strategy parameters: lamports, slots and ratios.
PARAMS = {
    "track_real": 1500000000, "min_buy": 20000000,
    "probe_buy": 12000000, "probe_real": 1500000000,
    "probe_slot": 28000, "late_slot": 50000, "no_buy_slot": 50500,
    "buy_slip": 900, "initial": 450000000, "max_position": 1400000000,
    "min_real": 5000000000, "max_real": 70000000000,
    "max_vq": 72000000000, "min_age": 25, "max_age": 2700,
    "min_trades": 16, "entry_growth": 0.3, "add_growth": 0.14,
    "add_gap": 110, "hard_stop": 0.16, "trail": 0.16,
    "outflow_exit": 0.11, "take_profit": 1.55, "max_hold": 3300,
    "hard_max_hold": 7200, "lock_profit": 1200000000,
}
P = PARAMS


class Coin:
    """Market state for one mint."""

    __slots__ = ("created", "last", "real", "vq", "vt", "trades",
                 "up", "down", "hist", "complete", "bought")

    def __init__(self, created, slot):
        self.created = created
        self.last = slot
        self.real = 0
        self.vq = 0
        self.vt = 0
        self.trades = 0
        self.up = 0
        self.down = 0
        self.hist = []
        self.complete = False
        self.bought = False


class Bot:
    def __init__(self, hello):
        self.capital = int(hello["capital"]["lamports"])
        caps = hello.get("caps", {})
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        fees = hello.get("fees", {})
        self.tx_fee = (int(fees.get("base_fee_lamports", 5000))
                       + int(fees.get("priority_fee_lamports", 100000)))
        self.trade_fee_bps = (int(fees.get("protocol_bps_fallback", 95))
                              + int(fees.get("creator_bps_fallback", 30)))
        self.coins = {}
        self.cash = self.capital
        self.positions = {}
        self.meta = {}
        self.pending = {}
        self.distinct_bought = set()
        self.first_slot = None
        self.seq = -1
        self.slot = -1
        self.next_id = 1
        self.batches = 0

    def coin(self, mint, created, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(created, slot)
            self.coins[mint] = found
        elif created is not None and found.created is None:
            found.created = created
        return found

    def note_reserves(self, coin, slot, real, vq, vt):
        if real > coin.real:
            coin.up += 1
        elif real < coin.real:
            coin.down += 1
        coin.real, coin.vq, coin.vt, coin.last = real, vq, vt, slot
        if real >= P["track_real"] and (not coin.hist or slot - coin.hist[-1][0] >= 25):
            coin.hist.append((slot, real))
            if len(coin.hist) > 28:
                del coin.hist[:-28]

    def apply(self, batch):
        self.seq, self.slot = batch["seq"], batch["slot"]
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills", []):
            self.pending.pop(fill.get("client_id"), None)
            if fill.get("side") == "buy" and fill.get("status") == "filled":
                self.distinct_bought.add(fill["mint"])
                coin = self.coins.get(fill["mint"])
                if coin is not None:
                    coin.bought = True
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for pos in account.get("positions", []):
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        touched = []
        for mark in batch.get("marks", []):
            coin = self.coin(mark["mint"], None, mark["slot"])
            if mark["slot"] >= coin.last:
                self.note_reserves(coin, mark["slot"],
                                   int(mark["real_quote_reserves"]),
                                   int(mark["virtual_quote_reserves"]),
                                   int(mark["virtual_token_reserves"]))
        for event in batch.get("events", []):
            kind = event.get("event")
            mint = event.get("mint")
            slot = event.get("slot", self.slot)
            if kind == "CreateEvent":
                coin = self.coin(mint, slot, slot)
                coin.vq = int(event["virtual_quote_reserves"])
                coin.vt = int(event["virtual_token_reserves"])
                coin.real = 0
                coin.last = slot
            elif kind == "TradeEvent":
                coin = self.coin(mint, None, slot)
                coin.trades += 1
                self.note_reserves(coin, slot,
                                   int(event["real_quote_reserves"]),
                                   int(event["virtual_quote_reserves"]),
                                   int(event["virtual_token_reserves"]))
                touched.append(mint)
            elif kind == "CompleteEvent":
                self.coin(mint, None, slot).complete = True
        self.batches += 1
        if self.batches % 2000 == 0 and len(self.coins) > 4000:
            cutoff = self.slot - 9000
            self.coins = {m: c for m, c in self.coins.items()
                          if c.last >= cutoff or m in self.positions or c.bought}
        return touched

    def sell_proceeds(self, mint, tokens):
        coin = self.coins.get(mint)
        if coin is None or coin.vt <= 0 or coin.vq <= 0 or tokens <= 0:
            return 0
        gross = coin.vq * tokens // (coin.vt + tokens)
        return gross * (10000 - self.trade_fee_bps) // 10000

    def equity(self):
        total = self.cash
        for mint, (tokens, cost) in self.positions.items():
            value = self.sell_proceeds(mint, tokens)
            total += value if value > 0 else cost
        return total

    def free_cash(self):
        free = self.cash
        for _mint, side, quote in self.pending.values():
            free -= self.tx_fee + (quote if side == "buy" else 0)
        return free

    def growth(self, coin, lookback, min_age):
        if len(coin.hist) < 2:
            return None
        target = self.slot - lookback
        best = None
        for slot, real in coin.hist:
            if slot <= self.slot - min_age:
                if best is None or abs(slot - target) < abs(best[0] - target):
                    best = (slot, real)
        if best is None or best[1] <= 0:
            return None
        return coin.real / best[1] - 1.0

    def recent_peak_real(self, coin, within):
        peak = coin.real
        for slot, real in coin.hist:
            if slot >= self.slot - within and real > peak:
                peak = real
        return peak

    def order(self, orders, side, mint, amount, slippage_bps):
        client_id = "o%d" % self.next_id
        self.next_id += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        orders.append({"side": side, "client_id": client_id, "mint": mint,
                       key: str(int(amount)),
                       "max_slippage_bps": int(slippage_bps)})
        self.pending[client_id] = (mint, side,
                                   int(amount) if side == "buy" else 0)

    def decide(self, touched):
        orders = []
        progress = self.slot - (self.first_slot or self.slot)
        pending_mints = {m for m, _s, _q in self.pending.values()}
        pnl = self.equity() - self.capital
        if pnl > P["lock_profit"]:
            scale = 0.55
        elif pnl > P["lock_profit"] // 3:
            scale = 0.8
        else:
            scale = 1.0
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders or mint in pending_mints:
                continue
            tokens, cost = self.positions[mint]
            coin = self.coins.get(mint)
            if coin is None or coin.complete or cost <= 0:
                continue
            meta = self.meta.setdefault(
                mint, {"entry_slot": self.slot, "peak": 1.0,
                       "tp_done": False, "last_add": self.slot,
                       "probe": False})
            ratio = self.sell_proceeds(mint, tokens) / cost
            meta["peak"] = max(meta["peak"], ratio)
            held = self.slot - meta["entry_slot"]
            peak_real = self.recent_peak_real(coin, 100)
            outflow = 1.0 - coin.real / peak_real if peak_real > 0 else 0.0
            sell_all, slip = False, 1200
            if ratio <= 1.0 - P["hard_stop"]:
                sell_all, slip = True, 2500
            elif outflow >= P["outflow_exit"] and held >= 30:
                sell_all, slip = True, 2500
            elif meta["peak"] >= 1.15 and ratio <= meta["peak"] * (1.0 - P["trail"]):
                sell_all = True
            elif held >= P["max_hold"] and ratio < 1.30:
                sell_all = True
            elif held >= P["hard_max_hold"]:
                sell_all = True
            elif meta["probe"] and held >= 700 and ratio < 1.30:
                sell_all = True
            elif progress >= P["late_slot"] and ratio > 1.03:
                sell_all = True
            if sell_all:
                self.order(orders, "sell", mint, tokens, slip)
                pending_mints.add(mint)
            elif not meta["tp_done"] and ratio >= P["take_profit"] and tokens > 2:
                self.order(orders, "sell", mint, tokens // 2, 1000)
                meta["tp_done"] = True
                pending_mints.add(mint)
        if progress >= P["no_buy_slot"]:
            return orders
        committed = len(set(self.positions)
                        | {m for m, s, _q in self.pending.values() if s == "buy"})
        free = self.free_cash()
        need_probes = progress >= P["probe_slot"] and len(self.distinct_bought) < 22
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders or mint in pending_mints:
                continue
            tokens, cost = self.positions[mint]
            coin = self.coins.get(mint)
            meta = self.meta.get(mint)
            if coin is None or coin.complete or meta is None or meta["probe"]:
                continue
            if self.slot - meta["last_add"] < P["add_gap"]:
                continue
            if cost >= P["max_position"]:
                continue
            growth = self.growth(coin, 150, 60)
            ratio = self.sell_proceeds(mint, tokens) / cost if cost else 0
            if growth is None or growth < P["add_growth"] or ratio < 1.02:
                continue
            cap = coin.real * self.order_bps // 10000
            amount = min(cap * 98 // 100, int(P["initial"] * 0.7 * scale),
                         P["max_position"] - cost)
            if amount >= P["min_buy"] and free >= amount + self.tx_fee:
                self.order(orders, "buy", mint, amount, P["buy_slip"])
                free -= amount + self.tx_fee
                meta["last_add"] = self.slot
                pending_mints.add(mint)
        if committed >= self.max_open:
            return orders
        scored = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in self.positions or mint in pending_mints:
                continue
            seen.add(mint)
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.bought or coin.created is None:
                continue
            age = self.slot - coin.created
            if age < P["min_age"] or age > P["max_age"]:
                continue
            if coin.vq > P["max_vq"]:
                continue
            cap = coin.real * self.order_bps // 10000
            if need_probes and coin.real >= P["probe_real"] and coin.trades >= 8:
                if cap >= P["probe_buy"]:
                    scored.append((-1.0, mint, True))
                continue
            if not (P["min_real"] <= coin.real <= P["max_real"]):
                continue
            if coin.trades < P["min_trades"] or cap < P["min_buy"]:
                continue
            growth = self.growth(coin, 150, 60)
            if growth is None or growth < P["entry_growth"]:
                continue
            short = self.growth(coin, 40, 20)
            if short is not None and short < -0.04:
                continue
            total = coin.up + coin.down
            if total >= 20 and coin.up / total < 0.52:
                continue
            scored.append((growth + 0.25 * (coin.up / max(1, total)), mint, False))
        scored.sort(key=lambda item: (-item[0], item[1]))
        buys = 0
        for _score, mint, probe in scored:
            if buys >= 3 or committed >= self.max_open:
                break
            if len(orders) >= self.max_orders:
                break
            coin = self.coins[mint]
            cap = coin.real * self.order_bps // 10000
            if probe:
                amount = min(cap * 98 // 100, P["probe_buy"])
            else:
                amount = min(cap * 98 // 100, int(P["initial"] * scale), free // 4)
            if amount < (P["probe_buy"] if probe else P["min_buy"]):
                continue
            if free < amount + self.tx_fee:
                continue
            self.order(orders, "buy", mint, amount, P["buy_slip"])
            free -= amount + self.tx_fee
            committed += 1
            buys += 1
            self.meta[mint] = {"entry_slot": self.slot, "peak": 1.0,
                               "tp_done": False, "last_add": self.slot,
                               "probe": probe}
        return orders


def main():
    out = sys.stdout
    bot = None
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = []
            try:
                touched = bot.apply(msg)
                orders = bot.decide(touched)
            except Exception as exc:
                print("batch error: %r" % (exc,), file=sys.stderr)
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": msg.get("seq", bot.seq),
                 "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

# Revision 2026-12-14: handwritten rewrite, strategy unchanged.
