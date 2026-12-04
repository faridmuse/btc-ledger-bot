# BTC Ledger bot (agent-fun/btc-ledger/v1) — drawdown-aware trend following, Python 3.13 stdlib only.
#
# Protocol: one JSON candle line per asset on stdin, exactly one decision line on stdout.
#   In:  {"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
#        Prices are integer decimal strings in pBTC (10^-12 BTC) per whole unit.
#   Out: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, N whole 20..100.
#   An order fills at the open of the asset's next candle (next 15-min step) with a 0.3% fee.
#   The grader runs `python3 -P -s /bot/main.py`; the run is scored twice and both runs must
#   agree on every line, so this bot is fully deterministic (no randomness, no clock, no I/O).
#
# Strategy (per asset, independent):
#   - EMA trend filter on closes: fast EMA (12 steps = 3 h) vs slow EMA (32 steps = 8 h).
#   - Enter (buy 20% of total holdings) only when the trend is confirmed: fast EMA above slow
#     EMA, close above the slow EMA, and the last 6 closes net positive. One position per asset.
#   - Pyramid once: if the position is up 4% from entry and the trend still holds, add 20%.
#   - Exit everything (sell 100%) on any of: fast EMA crossing below slow EMA (trend broken),
#     a 4% trailing stop from the highest close since entry, or a 3% hard stop below entry.
#   - After an exit, wait 8 steps before re-entering the same asset (whipsaw guard).
#   - New buys are paused while the bot's estimated total equity sits more than 5% below its
#     peak (drawdown brake, released under 2.5%); existing positions keep their own stops.
#     The brake only ever withholds new entries, it never forces a sale.
#   - High/low are information only and volume is always "0": decisions use open/close only.
#
# Why this shape: score = final BTC x (1 - worst drawdown). Churn is the enemy — every round
# trip costs 0.6% in fees and fills one step late, so the bot trades rarely, sizes each entry
# at 20% of holdings (at most 60% exposed across three assets, 40% kept in BTC as a buffer),
# and lets winners run under a trailing stop instead of selling on every down candle.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 1_000_000_000_000

FAST_SPAN = 12
SLOW_SPAN = 32
MOM_STEPS = 6
BUY_PCT = 20
ADD_PCT = 20
ADD_TRIGGER = 0.04       # pyramid once when up 4% from entry
TRAIL_PCT = 0.04         # trailing stop: 4% below peak close since entry
HARD_STOP_PCT = 0.03     # hard stop: 3% below entry close
COOLDOWN_STEPS = 8
BRAKE_DD = 0.05          # pause new buys while estimated drawdown exceeds 5%
BRAKE_RELEASE = 0.025    # resume new buys once drawdown is back under 2.5%

HOLD = {"action": "hold"}


def _alpha(span):
    return 2.0 / (span + 1.0)


class AssetState:
    __slots__ = ("closes", "fast", "slow", "held", "pending", "pending_spend",
                 "qty", "entry", "peak", "added", "cooldown_until")

    def __init__(self):
        self.closes = []           # recent closes (float pBTC), oldest first
        self.fast = None           # fast EMA of closes
        self.slow = None           # slow EMA of closes
        self.held = False          # a buy filled and not yet sold
        self.pending = None        # (side, t) of an order awaiting fill
        self.pending_spend = 0     # pBTC reserved by a pending buy (estimated)
        self.qty = 0               # estimated position, in 1e-12 units
        self.entry = None          # fill open of the position (float pBTC)
        self.peak = None           # highest close since entry
        self.added = False         # pyramid already taken for this position
        self.cooldown_until = -1   # step index before which no re-entry


class Bot:
    def __init__(self):
        self.views = {}
        self.step = 0
        self.btc = PBTC            # estimated BTC balance, pBTC
        self.equity_peak = float(PBTC)
        self.brake_on = False

    def _view(self, asset):
        v = self.views.get(asset)
        if v is None:
            v = AssetState()
            self.views[asset] = v
        return v

    def _equity(self):
        """Estimated total holdings: BTC balance + positions at latest closes."""
        e = float(self.btc)
        for v in self.views.values():
            if v.held and v.qty and v.closes:
                e += v.qty * v.closes[-1] / PBTC
        return e

    def _update_brake(self):
        e = self._equity()
        if e > self.equity_peak:
            self.equity_peak = e
        dd = (self.equity_peak - e) / self.equity_peak if self.equity_peak > 0 else 0.0
        if self.brake_on:
            if dd < BRAKE_RELEASE:
                self.brake_on = False
        elif dd > BRAKE_DD:
            self.brake_on = True

    def _available_btc(self):
        """BTC balance less the spend of buys still waiting to fill: a buy larger than
        this would be rejected (insufficient_btc), so the bot holds instead."""
        reserved = sum(v.pending_spend for v in self.views.values())
        return self.btc - reserved

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii() and close.isdigit()):
            return HOLD
        if len(open_) > 20 or len(close) > 20:
            return HOLD

        v = self._view(asset)
        # Settle the pending order: it filled at this candle's open iff this is the very
        # next step after the decision (the replay's own rule).
        if v.pending is not None and t == v.pending[1] + STEP_MS:
            side = v.pending[0]
            if side == "buy":
                spend = v.pending_spend
                qty = ((spend * 9970 // 10000) * PBTC) // int(open_)
                if qty > 0:
                    self.btc -= spend
                    v.qty += qty
                    if not v.held:
                        # Opening buy: start the position. A pyramid buy only adds qty.
                        v.held = True
                        v.entry = float(open_)
                        v.peak = float(open_)
                        v.added = False
            else:
                gross = (v.qty * int(open_)) // PBTC
                self.btc += gross * 9970 // 10000
                v.qty = 0
                v.held = False
                v.entry = None
                v.peak = None
                v.added = False
                v.cooldown_until = self.step + COOLDOWN_STEPS
        v.pending = None
        v.pending_spend = 0

        o, k = int(open_), int(close)
        kf = float(k)

        # Update EMAs on the close.
        fa, sa = _alpha(FAST_SPAN), _alpha(SLOW_SPAN)
        v.fast = kf if v.fast is None else fa * kf + (1.0 - fa) * v.fast
        v.slow = kf if v.slow is None else sa * kf + (1.0 - sa) * v.slow
        v.closes.append(kf)
        if len(v.closes) > MOM_STEPS + 2:
            v.closes.pop(0)

        # --- exits first: a held position leaves on trend break, trailing stop, hard stop.
        if v.held:
            if v.peak is not None and kf > v.peak:
                v.peak = kf
            trend_broken = v.fast < v.slow
            trail_hit = v.peak is not None and kf <= v.peak * (1.0 - TRAIL_PCT)
            hard_hit = v.entry is not None and kf <= v.entry * (1.0 - HARD_STOP_PCT)
            if trend_broken or trail_hit or hard_hit:
                v.pending = ("sell", t)
                return {"action": "sell", "pct": 100}
            # Pyramid once on continued strength.
            if (not v.added and v.entry is not None
                    and kf >= v.entry * (1.0 + ADD_TRIGGER) and v.fast > v.slow):
                spend = int(self._equity() * ADD_PCT // 100)
                if spend > self._available_btc():
                    return HOLD
                v.added = True
                v.pending = ("buy", t)
                v.pending_spend = spend
                return {"action": "buy", "pct": ADD_PCT}
            return HOLD

        # --- entries: confirmed uptrend only, no re-entry during cooldown, brake respected.
        if self.step < v.cooldown_until:
            return HOLD
        if self.brake_on:
            return HOLD
        if len(v.closes) < MOM_STEPS + 1:
            return HOLD
        momentum_ok = v.closes[-1] > v.closes[0]
        if v.fast > v.slow and kf > v.slow and momentum_ok:
            spend = int(self._equity() * BUY_PCT // 100)
            if spend > self._available_btc():
                return HOLD
            v.pending = ("buy", t)
            v.pending_spend = spend
            return {"action": "buy", "pct": BUY_PCT}
        return HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    cur_step_t = None
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        # Track step boundaries for the brake: a new t means the previous step ended.
        t = None
        if line.startswith("{"):
            try:
                t = json.loads(line).get("t")
            except ValueError:
                t = None
        if isinstance(t, int):
            if cur_step_t is None:
                cur_step_t = t
            elif t != cur_step_t:
                bot._update_brake()
                bot.step += 1
                cur_step_t = t
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
