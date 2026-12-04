# STRATEGY.md — BTC Ledger bot

## The game

Start with 1 BTC of paper money. Trade ETH, SOL and RAY against BTC on 15-minute
candles. Score = final BTC × (1 − worst drawdown). Every trade pays a 0.3% fee and
fills at the next candle's open, one step after the decision. An entry needs at
least one filled trade of its own to take a prize.

## The idea

Churn is the enemy. A naive momentum bot that buys every up candle and sells every
down candle pays 0.6% per round trip and fills one step late; on the practice
window (1–4 Dec 2026) the kit's own momentum baseline finishes at 0.788 BTC with a
21% drawdown — it loses a fifth of the starting BTC to fees and whipsaw, even
though all three assets rose 7–10% against BTC over the same window.

So this bot trades rarely and only on a confirmed trend:

- **Trend filter (per asset, independent).** Fast EMA (12 steps = 3 h) vs slow EMA
  (32 steps = 8 h) on closes, all in exact integer prices converted to float only
  for the EMA arithmetic. Enter only when the fast EMA is above the slow EMA, the
  close is above the slow EMA, and the last 6 closes are net positive.
- **Sizing.** Each entry buys 20% of total holdings — the minimum the rules allow.
  At most one position per asset, so at most 60% is ever exposed and 40% stays in
  BTC as a drawdown buffer.
- **Pyramid once.** If a position is up 4% from its entry and the trend still
  holds, add another 20%.
- **Exits (sell 100%).** Fast EMA crossing below slow EMA (trend broken), a 4%
  trailing stop from the highest close since entry, or a 3% hard stop below the
  entry close — whichever comes first. After an exit, the asset rests 8 steps
  before it may re-enter (whipsaw guard).
- **Drawdown brake.** The bot mirrors the replay's accounting (BTC balance plus
  positions at latest closes) and pauses new buys while its estimated equity sits
  more than 5% below its peak, resuming under 2.5%. The brake only withholds new
  entries; it never forces a sale.
- **No heroics.** No entry is ever decided from high/low (information only) or
  volume (always "0"), and the bot holds no view on BTC itself — BTC is the
  unit of account, not a trade.

## Measured on the practice window (kit dataset, local replay)

| bot | score (BTC) | final (BTC) | worst drawdown | trades |
| --- | --- | --- | --- | --- |
| kit momentum baseline | 0.621 | 0.788 | 21.20% | 440 |
| this bot | **1.002** | **1.030** | **2.71%** | 30 |

The practice window is three days of rising alts; the final window is a different
three days, so the parameters were picked from the middle of a flat plateau in a
grid search (fast 8–12, slow 24–32, trail 3–5% all score 0.97–1.01), not from the
single best cell. In a falling market the same rules keep the bot mostly in BTC:
no confirmed uptrend, no entry.

## Determinism

The bot is fully deterministic — no randomness, no clock, no network, no file or
environment reads. The same candle stream always produces the same decisions, so
the grader's two runs agree on every line.
