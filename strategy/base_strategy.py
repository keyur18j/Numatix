"""Deterministic BaseStrategy implementation.

This module provides a single `BaseStrategy` class that maintains indicator state
for two timeframes (15m, 1h), generates deterministic entry/exit signals only
at candle close, and calculates position sizing. It performs no I/O, does not
place orders, and does not depend on whether it's running in backtest or live
mode.

Public methods (required signatures):
- on_candle_close(timeframe: str, candle: dict)
- check_entry_signal() -> dict | None
- check_exit_signal(current_price: float) -> bool
- calculate_position_size(equity: float, stop_distance: float) -> float

Indicator implementations (EMA, ATR) are self-contained and deterministic.
"""
from __future__ import annotations

from typing import Optional, Dict, Any


class _EMA:
    """Simple exponential moving average with SMA seed.

    Uses smoothing alpha = 2/(period+1). Until `period` values are seen the
    EMA value is None (seeded with SMA at initialization).
    """

    def __init__(self, period: int):
        self.period = int(period)
        self._mult = 2.0 / (self.period + 1)
        self._value: Optional[float] = None
        self._buffer: list[float] = []

    @property
    def value(self) -> Optional[float]:
        return self._value

    def update(self, price: float) -> None:
        if self._value is None:
            self._buffer.append(price)
            if len(self._buffer) == self.period:
                self._value = sum(self._buffer) / float(self.period)
            return

        # EMA update
        self._value = (price - self._value) * self._mult + self._value


class _ATR:
    """Wilder's ATR implementation (deterministic).

    - Uses period n
    - Initial ATR is SMA of first n TR values
    - Subsequent ATR uses Wilder's smoothing: ATR = (prev_atr*(n-1) + tr)/n
    """

    def __init__(self, period: int):
        self.period = int(period)
        self._buffer: list[float] = []
        self._atr: Optional[float] = None
        self._prev_close: Optional[float] = None

    @property
    def value(self) -> Optional[float]:
        return self._atr

    def update(self, high: float, low: float, close: float) -> None:
        if self._prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self._prev_close), abs(low - self._prev_close))

        if self._atr is None:
            self._buffer.append(tr)
            if len(self._buffer) == self.period:
                self._atr = sum(self._buffer) / float(self.period)
        else:
            # Wilder smoothing
            self._atr = (self._atr * (self.period - 1) + tr) / float(self.period)

        self._prev_close = close


class BaseStrategy:
    """Deterministic, multi-timeframe trading strategy core logic.

    Notes:
    - Timeframe strings expected: '15m' and '1h'
    - `on_candle_close` must be called for each closed candle (for both
      timeframes) to update indicator state.
    - `check_entry_signal` will return a signal dict (and mark an internal
      position as open) when deterministic entry conditions are met.
    - `check_exit_signal` should be called (typically at candle close, passing
      the candle's close price) to determine whether to exit an open
      position; it returns True when an exit signal is generated and clears
      the internal position state.
    """

    def __init__(self) -> None:
        # Indicator state per timeframe
        self._tf: Dict[str, Dict[str, Any]] = {
            "15m": {
                "ema20": _EMA(20),
                "ema50": _EMA(50),
                "atr14": _ATR(14),
                "last_close": None,
                "prev_ema20": None,
                "prev_ema50": None,
                "last_cross": None,  # 'LONG'|'SHORT'|None
                "last_cross_time": None,
            },
            "1h": {
                "ema50": _EMA(50),
                "ema200": _EMA(200),
            },
        }

        # Position tracking (None when no open position)
        # If set, contains keys: side, entry_price, stop_loss, take_profit, entry_time
        self.position: Optional[Dict[str, Any]] = None

        # Prevent duplicate entry signals from the same crossover/candle
        self._last_entry_signal_time: Optional[Any] = None

    def on_candle_close(self, timeframe: str, candle: dict) -> None:
        """Update indicators with the closed candle.

        Parameters
        - timeframe: '15m' or '1h'
        - candle: dict with keys 'open','high','low','close','timestamp'

        This method is deterministic and must be called for every closed
        candle in order for the strategy to function correctly.
        """
        if timeframe not in self._tf:
            raise ValueError("Unsupported timeframe; expected '15m' or '1h'")

        # Basic validation
        for k in ("open", "high", "low", "close"):
            if k not in candle:
                raise ValueError(f"Candle missing required key: {k}")

        close = float(candle["close"])
        high = float(candle["high"])
        low = float(candle["low"])

        state = self._tf[timeframe]

        if timeframe == "15m":
            # update prev values for crossover detection
            state["prev_ema20"] = state["ema20"].value
            state["prev_ema50"] = state["ema50"].value

            # update EMAs and ATR
            state["ema20"].update(close)
            state["ema50"].update(close)
            state["atr14"].update(high, low, close)

            # store last close time and price
            state["last_close"] = close

            # detect cross on this closed candle (only when both previous and
            # current EMA values exist)
            prev20 = state["prev_ema20"]
            prev50 = state["prev_ema50"]
            cur20 = state["ema20"].value
            cur50 = state["ema50"].value
            ts = candle.get("timestamp", None)

            state["last_cross"] = None
            state["last_cross_time"] = None

            if prev20 is not None and prev50 is not None and cur20 is not None and cur50 is not None:
                # Long crossover: prev20 <= prev50 and cur20 > cur50
                if prev20 <= prev50 and cur20 > cur50:
                    state["last_cross"] = "LONG"
                    state["last_cross_time"] = ts
                # Short crossover: prev20 >= prev50 and cur20 < cur50
                elif prev20 >= prev50 and cur20 < cur50:
                    state["last_cross"] = "SHORT"
                    state["last_cross_time"] = ts

        elif timeframe == "1h":
            # update EMAs for trend filter
            state["ema50"].update(close)
            state["ema200"].update(close)

    def check_entry_signal(self) -> dict | None:
        """Check deterministic entry conditions and return a signal dict.

        Returns a signal dict of the form:
        {
          "side": "LONG" or "SHORT",
          "entry_price": float,
          "stop_loss": float,
          "take_profit": float
        }

        The method will also mark an internal `self.position` to indicate an
        open position when a signal is generated. No orders are placed.
        """
        # Must have no open position
        if self.position is not None:
            return None

        tf15 = self._tf["15m"]
        tf1h = self._tf["1h"]

        # Ensure indicators are initialized
        ema50_1h = tf1h["ema50"].value
        ema200_1h = tf1h["ema200"].value
        ema20_15 = tf15["ema20"].value
        ema50_15 = tf15["ema50"].value
        atr14_15 = tf15["atr14"].value
        cross = tf15["last_cross"]
        cross_time = tf15["last_cross_time"]
        entry_price = tf15["last_close"]

        if any(v is None for v in (ema50_1h, ema200_1h, ema20_15, ema50_15, atr14_15, cross, entry_price)):
            return None

        # Do not re-emit for same crossover/candle
        if cross_time is not None and cross_time == self._last_entry_signal_time:
            return None

        # Trend filter (1h)
        is_bull = ema50_1h > ema200_1h
        is_bear = ema50_1h < ema200_1h

        stop_distance = 1.5 * atr14_15
        if stop_distance <= 0:
            return None

        if cross == "LONG" and is_bull:
            stop_loss = entry_price - stop_distance
            take_profit = entry_price + 2.0 * stop_distance
            signal = {
                "side": "LONG",
                "entry_price": float(entry_price),
                "stop_loss": float(stop_loss),
                "take_profit": float(take_profit),
            }

        elif cross == "SHORT" and is_bear:
            stop_loss = entry_price + stop_distance
            take_profit = entry_price - 2.0 * stop_distance
            signal = {
                "side": "SHORT",
                "entry_price": float(entry_price),
                "stop_loss": float(stop_loss),
                "take_profit": float(take_profit),
            }
        else:
            return None

        # Mark that we've generated a signal for this crossover/candle and
        # record a position (strategy internal tracking only)
        self._last_entry_signal_time = cross_time
        self.position = {
            "side": signal["side"],
            "entry_price": signal["entry_price"],
            "stop_loss": signal["stop_loss"],
            "take_profit": signal["take_profit"],
            "entry_time": cross_time,
        }

        return signal

    def check_exit_signal(self, current_price: float) -> bool:
        """Check deterministic exit conditions for an open position.

        Exits when any of the following are true (checked deterministically):
        - price hits stop loss
        - price hits take profit
        - opposite EMA crossover on 15m (must occur after entry)

        Returns True when an exit condition is met and clears the internal
        position state; otherwise returns False.
        """
        if self.position is None:
            return False

        side = self.position["side"]
        stop = self.position["stop_loss"]
        tp = self.position["take_profit"]
        entry_time = self.position.get("entry_time", None)

        # Price based exits
        if side == "LONG":
            if current_price <= stop or current_price >= tp:
                self.position = None
                return True
        else:  # SHORT
            if current_price >= stop or current_price <= tp:
                self.position = None
                return True

        # EMA crossover exit on 15m (opposite side) - ensure crossover
        # happened after our entry_time
        tf15 = self._tf["15m"]
        last_cross = tf15["last_cross"]
        last_cross_time = tf15["last_cross_time"]

        if last_cross_time is not None and entry_time is not None and last_cross_time > entry_time:
            if side == "LONG" and last_cross == "SHORT":
                self.position = None
                return True
            if side == "SHORT" and last_cross == "LONG":
                self.position = None
                return True

        return False

    def calculate_position_size(self, equity: float, stop_distance: float) -> float:
        """Calculate deterministic position size using risk-per-trade = 1%.

        Formula: position_size = (equity * 0.01) / stop_distance

        Raises ValueError if stop_distance is <= 0.
        """
        if stop_distance <= 0:
            raise ValueError("stop_distance must be > 0 to calculate position size")
        return (float(equity) * 0.01) / float(stop_distance)
