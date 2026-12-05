# BTC Ledger bot: EMA trend-following with volatility trailing stops.
#
# One decision per 15-minute candle line, quoted in BTC (agent-fun/btc-ledger/v1).
# Reads {"asset","t","open","high","low","close","volume":"0"} on stdin, answers
# {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N} on stdout.
#
# Strategy, per asset, in plain terms:
#   - Follow the trend: enter when the price sits above its slow EMA with the
#     fast EMA above the slow one and a positive 12-candle return, and never
#     chase a price stretched far above its slow EMA.
#   - Exit only on a real reversal: the close breaks below the slow EMA (by a
#     small margin), a wide volatility trailing stop below the best close since
#     entry, or a hard stop below the entry price. Small wiggles of the fast
#     EMA do not exit a position: on 15-minute candles they are noise, and
#     every exit costs 0.3% plus the next entry's 0.3%.
#   - Cap total exposure: never let more than MAX_INVESTED of total holdings sit
#     in positions, so a single bad leg cannot drag the equity curve deep.
#   - A drawdown guard liquidates everything if simulated equity falls DD_GUARD
#     below its peak, to keep the worst drawdown (which multiplies the score)
#     shallow. Once everything is flat again the guard re-arms from the new
#     level after a short cooldown, so one dip cannot strand the bot in BTC
#     for the rest of a recovering climb.
#   - No trades near the end of the window: orders decided on the last step
#     never fill, and a late fill has no time to be exited.
#
# The bot mirrors the replay's ledger in integers (pBTC, 10^-12 units) so it
# knows its BTC balance, its positions and its total holdings, and so it knows
# when a pending order filled (at the asset's next candle open) or was rejected
# (the asset had no candle at the next step). Prices for indicators are floats
# of the exact integer pBTC values; decisions never depend on float equality.
# Fully deterministic: no randomness, no clock, no network, stdlib only.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
FEE_BPS = 30
BPS = 10_000
START_PBTC = PBTC

# --- Strategy parameters (tuned on the practice window, Dec 1-4) ---
FAST_SPAN = 8          # fast EMA span, in candles (2 h)
SLOW_SPAN = 32         # slow EMA span, in candles (8 h)
MOM_LOOKBACK = 12      # momentum lookback, in candles (3 h)
MOM_MIN = 0.01
LONG_LOOKBACK = 48     # long-trend lookback, in candles (12 h)
LONG_MIN = 0.0         # minimum 48-candle return to enter
LONG_EXIT = -1.0
MAX_EXTEND = 1.04
BUY_PCT = 33
MAX_INVESTED = 0.99
ATR_SPAN = 14          # candles for the volatility (high-low) average
TRAIL_ATR_MULT = 12.0
PEAK_STOP = 1.0
HARD_STOP = 0.10
MOM_EXIT = -1.0
EXIT_MARGIN = 0.03
COOLDOWN = 6           # candles to wait after an exit before re-entering
DD_GUARD = 0.02        # liquidate all if equity falls this far below its peak
GUARD_COOLDOWN = 96    # steps with no entries after a guard liquidation
LAST_BUY_STEP = 282    # stop entering in the last few steps of the window

HOLD = {"action": "hold"}


def after_fee(x):
    return (x * (BPS - FEE_BPS)) // BPS


def value(qty, price):
    return (qty * price) // QTY_PER_UNIT


class AssetState:
    __slots__ = ("closes", "ranges", "ema_fast", "ema_slow", "prev_fast",
                 "prev_slow", "qty", "pending", "entry", "peak", "cooldown")

    def __init__(self):
        self.closes = []          # close prices, floats, oldest first
        self.ranges = []          # (high-low)/close per candle, floats
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.qty = 0              # units held, in 10^-12 units
        self.pending = None       # (side, t decided, amount) or None
        self.entry = 0.0          # close at which the position was entered (fill open approx)
        self.peak = 0.0           # best close since entry
        self.cooldown = 0         # candles left before a new entry is allowed


class Bot:
    def __init__(self):
        self.btc = START_PBTC
        self.assets = {}
        self.latest = {}          # asset -> latest close, int pBTC
        self.step = -1            # current step index (0-based)
        self.last_t = None
        self.equity_peak = START_PBTC
        self.guard_active = False
        self.guard_cooldown = 0   # steps left with no entries after a guard exit

    def state(self, asset):
        st = self.assets.get(asset)
        if st is None:
            st = AssetState()
            self.assets[asset] = st
        return st

    def equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0:
                e += value(st.qty, self.latest[a])
        return e

    def invested_frac(self):
        e = self.equity()
        if e <= 0:
            return 1.0
        inv = 0
        for a, st in self.assets.items():
            if st.qty > 0:
                inv += value(st.qty, self.latest[a])
        return inv / e

    def apply_pending(self, st, asset, t, open_):
        """A pending order decided on this asset's previous line filled at this
        candle's open when this is the very next step; otherwise it was rejected
        (no candle at the next step) and nothing changed."""
        p = st.pending
        st.pending = None
        if p is None:
            return
        side, decided_t, amount = p
        if t != decided_t + STEP_MS:
            return
        if side == "buy":
            q = (after_fee(amount) * QTY_PER_UNIT) // open_
            if q == 0:
                return
            self.btc -= amount
            st.qty += q
            st.entry = float(open_)
            st.peak = float(open_)
        else:
            gross = value(amount, open_)
            self.btc += after_fee(gross)
            st.qty -= amount
            if st.qty <= 0:
                st.qty = 0
                st.entry = 0.0
                st.peak = 0.0

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset = c.get("asset")
        t = c.get("t")
        open_ = c.get("open")
        high = c.get("high")
        low = c.get("low")
        close = c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        for v in (open_, high, low, close):
            if not (isinstance(v, str) and v.isascii() and v.isdigit()) or len(v) > 20:
                return HOLD
        o, h, l, k = int(open_), int(high), int(low), int(close)
        if o <= 0 or k <= 0:
            return HOLD

        if self.last_t is None or t != self.last_t:
            self.step += 1
            self.last_t = t
            if self.guard_cooldown > 0:
                self.guard_cooldown -= 1
        self.latest[asset] = k
        st = self.state(asset)

        # Fill (or rejection) of the order decided on this asset's last line.
        self.apply_pending(st, asset, t, o)

        # Indicators on this candle's close.
        cf = float(k)
        if st.ema_fast is None:
            st.ema_fast = cf
            st.ema_slow = cf
            st.prev_fast = cf
            st.prev_slow = cf
        else:
            st.prev_fast = st.ema_fast
            st.prev_slow = st.ema_slow
            af = 2.0 / (FAST_SPAN + 1)
            aslow = 2.0 / (SLOW_SPAN + 1)
            st.ema_fast = af * cf + (1.0 - af) * st.ema_fast
            st.ema_slow = aslow * cf + (1.0 - aslow) * st.ema_slow
        st.closes.append(cf)
        if len(st.closes) > 64:
            st.closes.pop(0)
        if h > 0 and k > 0:
            st.ranges.append((h - l) / k)
            if len(st.ranges) > ATR_SPAN:
                st.ranges.pop(0)
        if st.cooldown > 0:
            st.cooldown -= 1

        e = self.equity()
        if e > self.equity_peak:
            self.equity_peak = e
        # Once a guard liquidation has left everything flat, re-arm the guard
        # from the new level so the bot can trade a recovering climb again.
        if self.guard_active:
            flat = all(s.qty == 0 and s.pending is None for s in self.assets.values())
            if flat:
                self.equity_peak = e
                self.guard_active = False
                self.guard_cooldown = GUARD_COOLDOWN

        # Drawdown guard: liquidate everything, stop entering.
        if e < self.equity_peak * (1.0 - DD_GUARD):
            if st.qty > 0 and st.pending is None:
                st.pending = ("sell", t, st.qty)
                st.cooldown = COOLDOWN
                self.guard_active = True
                return {"action": "sell", "pct": 100}
            return HOLD

        if st.qty > 0:
            # Track the best close since entry for the trailing stop.
            if cf > st.peak:
                st.peak = cf
            atr = sum(st.ranges) / len(st.ranges) if st.ranges else 0.0
            trail = st.peak * (1.0 - TRAIL_ATR_MULT * atr) if atr > 0 else 0.0
            broke_trend = cf < st.ema_slow * (1.0 - EXIT_MARGIN)
            mom12 = (st.closes[-1] / st.closes[-1 - MOM_LOOKBACK] - 1.0) if len(st.closes) > MOM_LOOKBACK else 0.0
            ret48 = (st.closes[-1] / st.closes[-1 - LONG_LOOKBACK] - 1.0) if len(st.closes) > LONG_LOOKBACK else 0.0
            stopped = ((trail > 0.0 and cf < trail)
                       or cf < st.peak * (1.0 - PEAK_STOP)
                       or (st.entry > 0.0 and cf < st.entry * (1.0 - HARD_STOP))
                       or mom12 < MOM_EXIT
                       or ret48 < LONG_EXIT)
            if (broke_trend or stopped) and st.pending is None:
                st.pending = ("sell", t, st.qty)
                st.cooldown = COOLDOWN
                return {"action": "sell", "pct": 100}
            return HOLD

        # Flat: look for an entry.
        if st.pending is not None or st.cooldown > 0 or self.guard_cooldown > 0:
            return HOLD
        if self.step > LAST_BUY_STEP or self.step <= MOM_LOOKBACK:
            return HOLD
        if len(st.closes) <= MOM_LOOKBACK:
            return HOLD
        mom = st.closes[-1] / st.closes[-1 - MOM_LOOKBACK] - 1.0
        ret48 = (st.closes[-1] / st.closes[-1 - LONG_LOOKBACK] - 1.0) if len(st.closes) > LONG_LOOKBACK else -1.0
        uptrend = st.ema_fast > st.ema_slow and cf > st.ema_slow
        not_stretched = cf < st.ema_slow * MAX_EXTEND
        if uptrend and mom > MOM_MIN and ret48 > LONG_MIN and not_stretched:
            if self.invested_frac() + BUY_PCT / 100.0 > MAX_INVESTED:
                return HOLD
            spend = (e * BUY_PCT) // 100
            waiting = sum(s.pending[2] for s in self.assets.values()
                          if s.pending is not None and s.pending[0] == "buy")
            if spend > self.btc - waiting or spend <= 0:
                return HOLD
            st.pending = ("buy", t, spend)
            return {"action": "buy", "pct": BUY_PCT}
        return HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
