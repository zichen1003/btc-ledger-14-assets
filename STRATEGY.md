# Strategy

A trend-following bot for 15-minute candles quoted in BTC (ETH, SOL, RAY).
It reads one candle line at a time on stdin and answers each with a hold,
a buy or a sell, then exits when stdin closes. Fully deterministic: no
randomness, no clock, no network, Python standard library only.

## Ledger model

The bot mirrors the replay's ledger in exact integers (pBTC, 10^-12 units)
so it always knows its BTC balance, its positions and its total holdings:

- A pending buy's BTC still counts as BTC until it fills; a pending sell's
  quantity still counts at the latest close until it fills.
- An order decided on an asset's line fills at the open of that asset's next
  candle. If the next line for that asset arrives later than one step after
  the decision, the order was rejected (no candle at the next step) and
  nothing changed.
- A buy is only sent when the simulated BTC balance can cover its spend
  after pending buys; a sell of 100% always closes the whole position.

## Entries

Per asset, the bot enters only when all of these hold:

- the price sits above its slow EMA (32 candles, 8 h) and the fast EMA
  (8 candles, 2 h) is above the slow one — the trend points up;
- the 12-candle return (3 h) is above +1% — the move has strength, not
  just a drift;
- the 48-candle return (12 h) is above 0 — the longer trend agrees;
- the close is not stretched more than 4% above the slow EMA — no chasing.

Each entry spends 33% of total holdings. Total exposure is capped at 99%
of holdings, so at most the three assets are held at once. After an exit
the asset rests 6 candles before it may be entered again, and no entries
are made in the last few steps of the window (an order decided on the last
step never fills).

## Exits

A position is sold in full (100%) when any of these fires:

- the close breaks more than 3% below the slow EMA — the trend is gone;
- the close falls more than 12 ATRs below the best close since entry, where
  ATR is the mean (high − low) / close of the last 14 candles — a wide
  volatility trailing stop that lets a normal pullback breathe;
- the close falls more than 10% below the entry price — a hard stop.

Small wiggles of the fast EMA never exit a position: on 15-minute candles
they are noise, and every round trip costs 0.3% each way.

## Drawdown guard

The bot tracks its simulated equity peak. If equity falls 2% below the
peak, it liquidates every position at once — the score is final BTC times
one minus the worst drawdown, so a deep drawdown is as costly as a loss.
After a guard liquidation the bot waits 24 hours (96 steps) before it may
enter again, and the guard re-arms from the new equity level, so one dip
cannot strand it in BTC for the rest of a recovering climb.

## Practice-window result

On the kit's practice window (2026-12-01 to 2026-12-04, 288 steps) the bot
scores **1.0568 BTC** (final 1.0778 BTC, worst drawdown 1.95%, 3 trades,
one buy per asset, no sells): it buys each asset once the uptrend is
confirmed and holds it to the end. The kit's `grade-local` reproduces
this byte for byte.
