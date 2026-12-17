#!/usr/bin/env python3
"""Solana hourly bars, Dec 17: momentum leaders, breadth-gated exposure.

Holds up to four names when the universe trends up, retreats toward cash
when breadth collapses, cuts losers fast. Long-only, deterministic. v2
"""
import json
import math
import sys

K = 4
EVERY = 12
W_MAX = 0.24
W_MIN = 0.05
CUT = -0.05
TRAIL = 0.06
SLIP = 300
SEED_EXPO = 0.35
LOYALTY = 0.35
LATE = 64
FORCE_AT = 40


def mid(xs):
    ys = sorted(xs)
    if not ys:
        return 0.0
    n = len(ys)
    return ys[n // 2] if n % 2 else (ys[n // 2 - 1] + ys[n // 2]) / 2.0


def smooth(values, span):
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc += k * (v - acc)
    return acc


def vol_of(closes):
    window = closes[-25:]
    rets = [window[i] / window[i - 1] - 1.0
            for i in range(1, len(window)) if window[i - 1] > 0]
    if len(rets) < 3:
        return 0.006
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0025)


class Trader:
    def __init__(self, hello):
        self.hello = hello
        self.names = [s["symbol"] for s in hello["symbols"]]
        self.info = {s["symbol"]: s for s in hello["symbols"]}
        self.qscale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.worth = self.cash
        self.held = {}
        self.closes = {s: [] for s in self.names}
        self.opens = {s: [] for s in self.names}
        self.highs = {}
        self.seq = -1
        self.warm = int(hello.get("warmup_bars", 0) or 0)
        self.owe_rebalance = False
        self.last_turn = -100
        self.n_fills = 0
        self.n_orders = 0
        self.best_worth = self.worth
        self._expo_at = -1
        self._expo_val = SEED_EXPO
        self._expo_smooth = SEED_EXPO

    def ingest(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
                self.opens[sym].append(int(bar["o"]))
        self.n_fills += sum(1 for f in batch.get("fills", [])
                            if f.get("status") == "filled")
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.worth = int(acct["equity_quote_units"])
        self.best_worth = max(self.best_worth, self.worth)
        self.held = {}
        for p in acct.get("positions", []):
            if int(p["qty"]) > 0:
                self.held[p["symbol"]] = (int(p["qty"]),
                                          int(p["cost_quote_units"]))
        for sym in list(self.highs):
            if sym not in self.held:
                del self.highs[sym]
        for sym in self.held:
            px = self.last_px(sym)
            if px is not None:
                self.highs[sym] = max(self.highs.get(sym, px), px)

    def last_px(self, sym):
        hist = self.closes.get(sym) or []
        return hist[-1] if hist else None

    def worth_of(self, sym):
        if sym not in self.held:
            return 0
        qty = self.held[sym][0]
        px = self.last_px(sym)
        if px is None:
            return 0
        m = self.info[sym]
        scale = 10 ** (m["qty_scale"] + m["price_scale"] - self.qscale)
        return qty * px // scale

    def gain(self, sym, bars):
        hist = self.closes[sym]
        if len(hist) > bars and hist[-1 - bars] > 0:
            return hist[-1] / hist[-1 - bars] - 1.0
        if hist and self.opens[sym] and self.opens[sym][0] > 0:
            raw = hist[-1] / self.opens[sym][0] - 1.0
            return raw * bars / max(1, len(hist))
        return 0.0

    def grade(self, sym):
        mom = (0.34 * self.gain(sym, 3) + 0.30 * self.gain(sym, 6)
               + 0.21 * self.gain(sym, 12) + 0.15 * self.gain(sym, 24))
        hist = [float(c) for c in self.closes[sym]]
        trend = hist[-1] / smooth(hist, 12) - 1.0 if len(hist) >= 6 else 0.0
        return (mom + 0.6 * trend) / (vol_of(hist) * math.sqrt(6.0)), mom

    def exposure(self):
        if self._expo_at == self.seq:
            return self._expo_val
        if self.seq - self.warm < 2:
            self._expo_at, self._expo_val = self.seq, SEED_EXPO
            return SEED_EXPO
        med12 = mid([self.gain(s, 12) for s in self.names])
        med24 = mid([self.gain(s, 24) for s in self.names])
        up = 0
        for sym in self.names:
            hist = [float(c) for c in self.closes[sym]]
            if len(hist) >= 6 and hist[-1] > smooth(hist, 12):
                up += 1
            elif self.gain(sym, 12) > 0:
                up += 1
        breadth = up / max(1, len(self.names))
        level = (0.52 + 13.0 * med12 + 5.0 * med24) * (0.45 + 0.55 * breadth)
        if self.best_worth > 0 and self.worth < 0.92 * self.best_worth:
            level *= 0.55
        raw = max(0.0, min(1.0, level))
        step = max(-0.35, min(0.35, raw - self._expo_smooth))
        self._expo_smooth += step
        self._expo_at, self._expo_val = self.seq, self._expo_smooth
        return self._expo_smooth

    def weights(self):
        table = []
        for s in self.names:
            if self.last_px(s) is None:
                continue
            sc, mom = self.grade(s)
            if s in self.held:
                sc += LOYALTY
            table.append((sc, mom, s))
        table.sort(reverse=True)
        expo = self.exposure()
        if expo < 0.04:
            return {}
        age = self.seq - self.warm
        floor = -1.0 if age < 6 else (-0.015 if expo > 0.45 else 0.0)
        picks = [t for t in table[:K] if t[1] > floor or t[0] > 0.6]
        if not picks:
            return {}
        top = picks[0][0]
        raw = {s: math.exp(max(-1.2, min(0.0, (sc - top) / 1.5)))
               for sc, _mom, s in picks}
        denom = sum(raw.values())
        out = {}
        for _sc, _mom, sym in picks:
            w = min(W_MAX, expo * raw[sym] / denom)
            if w >= W_MIN:
                out[sym] = w
        room = expo - sum(out.values())
        for _sc, _mom, sym in picks:
            if room <= 0.005 or sym not in out:
                continue
            add = min(room, W_MAX - out[sym])
            if add > 0:
                out[sym] += add
                room -= add
        return out

    def tag(self, sym):
        self.n_orders += 1
        return "o%d-%s" % (self.n_orders, sym.lower())

    def exit_order(self, sym, qty):
        return {"side": "sell", "client_id": self.tag(sym), "symbol": sym,
                "qty": str(int(qty)), "max_slippage_bps": SLIP}

    def act(self):
        if self.seq < self.warm:
            return []
        doomed = []
        for sym, (_qty, cost) in sorted(self.held.items()):
            value = self.worth_of(sym)
            px = self.last_px(sym)
            peak = self.highs.get(sym)
            if cost > 0 and value < cost * (1.0 + CUT):
                doomed.append(sym)
            elif peak and px and px < peak * (1.0 - TRAIL):
                doomed.append(sym)
        if doomed:
            self.owe_rebalance = True
            return [self.exit_order(s, self.held[s][0]) for s in doomed]

        age = self.seq - self.warm
        on_schedule = age % EVERY == 0
        starved = age >= FORCE_AT and self.n_fills < 10
        invested = sum(self.worth_of(s) for s in self.held) / max(1, self.worth)
        flip = (age % 3 == 0 and self.seq - self.last_turn >= 3
                and self.exposure() < 0.15 and invested > 0.35)
        if not (self.owe_rebalance or starved or flip
                or (on_schedule and self.seq - self.last_turn >= 3)):
            return []
        self.owe_rebalance = False
        self.last_turn = self.seq

        want = self.weights()
        if age >= LATE:
            want = {s: w for s, w in want.items() if s in self.held}

        equity = max(1, self.worth)
        sells, buys = [], []
        for sym, (qty, _cost) in sorted(self.held.items()):
            goal = want.get(sym, 0.0) * equity
            value = self.worth_of(sym)
            if goal <= 0:
                sells.append(self.exit_order(sym, qty))
            elif value > goal * 1.4 and value - goal > 0.03 * equity:
                trim = int(qty * (value - goal) / max(1, value))
                if trim > 0:
                    sells.append(self.exit_order(sym, trim))
        cash_left = self.cash
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        for sym, w in sorted(want.items(), key=lambda kv: -kv[1]):
            goal = w * equity
            gap = goal - self.worth_of(sym)
            if gap < max(0.025 * equity, 0.3 * goal):
                continue
            notional = int(min(gap, cash_left * 0.995, W_MAX * equity - self.worth_of(sym)))
            if notional < min_notional:
                continue
            buys.append({"side": "buy", "client_id": self.tag(sym),
                         "symbol": sym,
                         "notional_quote_units": str(notional),
                         "max_slippage_bps": SLIP})
            cash_left -= notional
        if buys and cash_left < 0.02 * equity and sells:
            self.owe_rebalance = True
        elif sells and not buys and want:
            self.owe_rebalance = True
        cap = int(self.hello["caps"]["max_orders_per_bar"])
        return (sells + buys)[:cap]


def run():
    trader = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            trader = Trader(msg)
        elif kind == "batch" and trader is not None:
            trader.ingest(msg)
            reply = {"type": "reply", "seq": trader.seq, "orders": trader.act()}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    run()
