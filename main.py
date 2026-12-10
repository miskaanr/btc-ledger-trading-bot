"""BTC Ledger trading bot using a deterministic, drawdown-aware EMA crossover strategy.

Protocol and malformed-candle hold rule:
    Reads one JSON candle object per line from stdin and writes exactly one
    JSON decision per candle to stdout (``hold``, ``buy`` with ``pct`` 20-100,
    or ``sell`` with ``pct`` 20-100) before reading the next line. Any malformed
    candle line (invalid JSON, missing required fields, or non-positive/invalid
    integer prices) immediately produces ``{"action":"hold"}`` without mutating
    per-asset state or terminating the process.

Fallback-step constants and sizing:
    - ``FALLBACK_TREND_CLOSES`` (240): if no trade has been attempted yet and an
      asset has at least 240 valid closes in a qualifying uptrend, emit a
      ``buy`` with ``BUY_TREND_PCT`` (``pct`` 25).
    - ``FALLBACK_FORCE_CLOSES`` (260): if no trade has been attempted yet by 260
      valid closes on an asset, emit an unconditional ``buy`` with
      ``BUY_FALLBACK_PCT`` (``pct`` 20) to guarantee a filled trade within a
      288-step window.
    - Exits sell the entire asset position with ``SELL_ALL_PCT`` (``pct`` 100).
"""

from fractions import Fraction
import json
import sys

SHORT_PERIOD = 12
LONG_PERIOD = 48
ALPHA_SHORT = Fraction(2, SHORT_PERIOD + 1)
ALPHA_LONG = Fraction(2, LONG_PERIOD + 1)
CROSSOVER_LOOKBACK = 5

MIN_EMA_GAP_RATIO = Fraction(15, 10000)      # 0.15% minimum EMA separation
DRAWDOWN_STOP_RATIO = Fraction(96, 100)      # 4.0% max drawdown below entry price
LONG_EMA_EXIT_RATIO = Fraction(995, 1000)    # 0.5% max drop below long EMA

BUY_TREND_PCT = 25
BUY_FALLBACK_PCT = 20
SELL_ALL_PCT = 100

FALLBACK_TREND_CLOSES = 240
FALLBACK_FORCE_CLOSES = 260

HOLD_DECISION = {"action": "hold"}


def _parse_positive_int(value: object) -> int | None:
    """Parse a positive integer from a JSON string or integer value."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped, 10)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def _parse_candle(raw_line: str) -> tuple[str, int, int] | None:
    """Validate one JSON candle line and return (asset, open_price, close_price)."""
    text = raw_line.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None

    if not isinstance(payload, dict):
        return None

    asset = payload.get("asset")
    if not isinstance(asset, str) or not asset.strip():
        return None

    if "t" in payload:
        timestamp = payload["t"]
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            return None

    open_price = _parse_positive_int(payload.get("open"))
    close_price = _parse_positive_int(payload.get("close"))
    if open_price is None or close_price is None:
        return None

    for optional_price_key in ("high", "low"):
        if optional_price_key in payload:
            if _parse_positive_int(payload[optional_price_key]) is None:
                return None

    return asset, open_price, close_price


def _update_ema(
    prev_ema: Fraction | None,
    close_price: int,
    closes: list[int],
    period: int,
    alpha: Fraction,
) -> Fraction | None:
    """Update an exact-Fraction EMA once enough closes have accumulated."""
    count = len(closes)
    if count < period:
        return None
    if prev_ema is None:
        return Fraction(sum(closes[-period:]), period)
    return alpha * close_price + (1 - alpha) * prev_ema


class AssetState:
    """Per-asset rolling close history, EMAs, crossover state, and position tracking."""

    def __init__(self) -> None:
        self.closes: list[int] = []
        self.ema_short: Fraction | None = None
        self.ema_long: Fraction | None = None
        self.last_bullish_cross_step: int | None = None
        self.holding: bool = False
        self.entry_price: int | None = None
        self.pending_action: str | None = None

    def settle_pending(self, open_price: int) -> None:
        """Apply a pending buy or sell fill at the current candle's open price."""
        if self.pending_action == "buy":
            self.holding = True
            self.entry_price = open_price
        elif self.pending_action == "sell":
            self.holding = False
            self.entry_price = None
        self.pending_action = None

    def step(self, open_price: int, close_price: int, trade_attempted: bool) -> dict[str, object]:
        """Advance state by one valid candle and return the trading decision."""
        self.settle_pending(open_price)
        self.closes.append(close_price)
        step_idx = len(self.closes)

        prev_short = self.ema_short
        prev_long = self.ema_long

        self.ema_short = _update_ema(
            prev_short, close_price, self.closes, SHORT_PERIOD, ALPHA_SHORT
        )
        self.ema_long = _update_ema(
            prev_long, close_price, self.closes, LONG_PERIOD, ALPHA_LONG
        )

        if self.ema_short is None or self.ema_long is None:
            return HOLD_DECISION

        crossed_above = (
            prev_short is not None
            and prev_long is not None
            and prev_short <= prev_long
            and self.ema_short > self.ema_long
        )
        crossed_below = (
            prev_short is not None
            and prev_long is not None
            and prev_short >= prev_long
            and self.ema_short < self.ema_long
        )

        if crossed_above:
            self.last_bullish_cross_step = step_idx
        elif crossed_below:
            self.last_bullish_cross_step = None

        if self.holding:
            drawdown_hit = (
                self.entry_price is not None
                and close_price < self.entry_price * DRAWDOWN_STOP_RATIO
            )
            below_long_ema = close_price < self.ema_long * LONG_EMA_EXIT_RATIO
            if crossed_below or drawdown_hit or below_long_ema:
                self.pending_action = "sell"
                return {"action": "sell", "pct": SELL_ALL_PCT}
            return HOLD_DECISION

        ema_gap = self.ema_short - self.ema_long
        gap_ok = ema_gap > MIN_EMA_GAP_RATIO * close_price
        price_above_short = close_price > self.ema_short
        recent_cross = (
            self.last_bullish_cross_step is not None
            and (step_idx - self.last_bullish_cross_step) < CROSSOVER_LOOKBACK
        )

        if recent_cross and price_above_short and gap_ok:
            self.pending_action = "buy"
            return {"action": "buy", "pct": BUY_TREND_PCT}

        if not trade_attempted:
            if step_idx >= FALLBACK_TREND_CLOSES and self.ema_short > self.ema_long and price_above_short and gap_ok:
                self.pending_action = "buy"
                return {"action": "buy", "pct": BUY_TREND_PCT}
            if step_idx >= FALLBACK_FORCE_CLOSES:
                self.pending_action = "buy"
                return {"action": "buy", "pct": BUY_FALLBACK_PCT}

        return HOLD_DECISION


def main() -> None:
    """Read JSON candle lines from stdin and emit one JSON decision line per input line."""
    states: dict[str, AssetState] = {}
    trade_attempted = False

    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            break

        parsed = _parse_candle(raw_line)
        if parsed is None:
            decision: dict[str, object] = HOLD_DECISION
        else:
            asset, open_price, close_price = parsed
            state = states.get(asset)
            if state is None:
                state = AssetState()
                states[asset] = state
            decision = state.step(open_price, close_price, trade_attempted)
            if decision["action"] != "hold":
                trade_attempted = True

        sys.stdout.write(json.dumps(decision, separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
