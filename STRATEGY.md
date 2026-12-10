# Strategy Overview

This bot runs a deterministic, trend-following, drawdown-aware strategy across ETH, SOL, and RAY on 15-minute candles priced in pBTC (`10^-12 BTC`). Every ratio calculation uses exact Python integer and `Fraction` arithmetic so repeated runs over the same candle stream produce identical decisions.

## 1. Per-Asset EMA Crossover

For each asset independently, the bot tracks close prices and maintains two exponential moving averages:

- **Short EMA (12 candles):** smoothing factor `2 / 13`
- **Long EMA (48 candles):** smoothing factor `2 / 49`

Until an asset accumulates 48 valid closes, the bot emits `{"action":"hold"}` to allow both EMAs to warm up cleanly.

## 2. Entry Discipline & Fee Awareness

Because fills occur at the asset's next candle open with a `0.3%` fee, the bot filters out weak or noisy crossovers before issuing a buy:

- A bullish crossover (`short EMA` crossing above `long EMA`) must have occurred within the last 5 candles.
- The latest close price must be strictly above the short EMA.
- The EMA spread (`short EMA - long EMA`) must exceed `0.15%` of the latest close price so expected trend momentum justifies the round-trip fee impact.
- The bot only buys when it does not already hold a position in that asset.

## 3. Position Sizing (`pct`)

- **Trend-following buy:** `pct: 25` (`25%` of total holdings) to scale into confirmed uptrends while keeping capital reserved and limiting single-asset drawdown exposure.
- **Unconditional fallback buy:** `pct: 20` (`20%` of total holdings) to keep risk minimal when satisfying the minimum-trade rule.
- **Exit sell:** `pct: 100` (`100%` of total holdings, closing the asset's position) so losing or reversing trends are exited decisively.

## 4. Drawdown Guard & Exit Rules

When holding a position, the bot tracks the entry price as the open price of the candle following the buy decision. It issues `{"action":"sell","pct":100}` if any of the following occur:

1. **Trend reversal:** `short EMA` crosses below `long EMA`.
2. **Drawdown stop:** the latest close falls more than `4%` below the recorded entry price.
3. **Structure breakdown:** the latest close falls more than `0.5%` below the `long EMA`.

## 5. Minimum-Trade Fallback

To guarantee at least one filled trade within a 288-step window when no prior trade has been attempted:

- At **240+ closes** on an asset with `short EMA > long EMA`, `close > short EMA`, and EMA gap above `0.15%`, buy with `pct: 25`.
- At **260+ closes** on an asset if still no trade has been attempted, buy with `pct: 20` unconditionally.

## 6. Malformed-Candle Hold Fallback

Every line read from `stdin` must be answered with exactly one decision on `stdout` before the next line arrives, and the bot must never crash or exit early. If a line contains invalid JSON, missing required fields (`asset`, `open`, `close`), or non-positive/non-integer prices, the bot immediately answers `{"action":"hold"}` without mutating asset state.
