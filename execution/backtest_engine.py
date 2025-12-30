"""Backtest engine that bridges `backtesting` framework with `BaseStrategy`.

Responsibilities:
- Load 15m and 1h candle series (pandas DataFrame with datetime index)
- Feed 1h and 15m closed candles to `BaseStrategy.on_candle_close()`
- Execute trades strictly based on BaseStrategy signals
- Log completed trades via `utils.trade_logger.append_trade`

The engine does not modify strategy logic; it treats it as a black box.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import pandas as pd

from backtesting import Backtest, Strategy

from strategy.base_strategy import BaseStrategy
from utils.trade_logger import append_trade

logger = logging.getLogger(__name__)


@dataclass
class BacktestEngineConfig:
    initial_capital: float = 100000.0
    symbol: str = "UNKNOWN"


class EngineStrategy(Strategy):
    """Bridges Backtesting.Strategy.next() events to BaseStrategy."""
    # Parameters expected by backtesting library (declared as class vars)
    base_strategy = None
    tf1h = None
    symbol = None
    trade_logger = None

    def init(self) -> None:
        # objects passed via params
        # backtesting library exposes passed parameters via self._params
        self._bs: BaseStrategy = self._params["base_strategy"]
        self._tf1h: pd.DataFrame = self._params["tf1h"]
        self._symbol: str = self._params["symbol"]
        self._trade_logger = self._params.get("trade_logger")

        # keep a pointer to last 1h index processed to avoid duplicate feeds
        self._last_1h_ts: Optional[pd.Timestamp] = None

    def next(self) -> None:
        # current bar close timestamp
        ts = self.data.index[-1].to_pydatetime()
        pd_ts = pd.Timestamp(ts)

        # If a 1h candle ends at this timestamp, feed it first so trend filter
        # is available for entry checks on this 15m close.
        if pd_ts in self._tf1h.index and (self._last_1h_ts is None or pd.Timestamp(self._last_1h_ts) != pd_ts):
            row = self._tf1h.loc[pd_ts]
            # DataFrame columns may be 'open' or 'Open' depending on source; handle both
            candle1h = {
                "timestamp": ts,
                "open": float(row.get("open", row.get("Open"))),
                "high": float(row.get("high", row.get("High"))),
                "low": float(row.get("low", row.get("Low"))),
                "close": float(row.get("close", row.get("Close"))),
                "volume": float(row.get("volume", row.get("Volume", 0.0))),
            }
            logger.debug("Candle close -> 1h -> Strategy (%s)", ts)
            self._bs.on_candle_close("1h", candle1h)
            self._last_1h_ts = ts

        # Feed 15m candle
        # handle missing Volume gracefully
        try:
            vol = float(self.data.Volume[-1])
        except Exception:
            vol = 0.0

        candle15 = {
            "timestamp": ts,
            "open": float(self.data.Open[-1]),
            "high": float(self.data.High[-1]),
            "low": float(self.data.Low[-1]),
            "close": float(self.data.Close[-1]),
            "volume": vol,
        }
        logger.debug("Candle close -> 15m -> Strategy (%s)", ts)
        self._bs.on_candle_close("15m", candle15)

        # ENTRY: if no open backtest position and strategy returns a signal -> execute entry
        if self.position is None and self._bs.position is None:
            signal = self._bs.check_entry_signal()
            if signal is not None:
                logger.info("Entry signal generated: %s", signal)

                entry_price = signal["entry_price"]
                stop_distance = abs(entry_price - signal["stop_loss"])

                # Determine quantity using strategy's method (risk = 1% equity)
                try:
                    qty = self._bs.calculate_position_size(self.equity, stop_distance)
                except Exception:
                    logger.exception("Failed to calculate position size")
                    qty = 0.0

                if qty <= 0:
                    logger.warning("Calculated non-positive qty=%s; skipping entry", qty)
                        # Clear strategy internal position state since we did not actually execute an order
                    try:
                        self._bs.position = None
                        self._bs._last_entry_signal_time = None
                    except Exception:
                        logger.exception("Failed to rollback strategy position state")
                else:
                    side = signal["side"]
                    if side == "LONG":
                        logger.info("Executing LONG entry @%s qty=%s", entry_price, qty)
                        self.buy(size=qty)
                    else:
                        logger.info("Executing SHORT entry @%s qty=%s", entry_price, qty)
                        self.sell(size=qty)

        # EXIT: if we have a backtest position open, consult strategy exit signal
        if self.position is not None:
            current_price = float(self.data.Close[-1])
            # Ask strategy whether to exit (strategy will clear its internal position when exit is True)
            should_exit = self._bs.check_exit_signal(current_price)
            if should_exit:
                logger.info("Exit signal generated; closing position @%s", current_price)

                # Capture exit details prior to close
                pos = self.position
                entry_price = pos.entry_price
                quantity = abs(pos.size)
                side = "LONG" if pos.is_long else "SHORT"

                # Close the position in the backtest
                pos.close()

                # Log the completed trade
                trade = {
                    "timestamp": datetime.utcnow(),
                    "symbol": self._symbol,
                    "side": side,
                    "entry_price": entry_price,
                    "exit_price": current_price,
                    "quantity": quantity,
                }
                # Use injected logger function if provided
                try:
                    self._trade_logger(trade)
                except Exception:
                    # fallback
                    append_trade(trade)


class BacktestEngine:
    """High-level engine to run the backtest."""

    def __init__(self, tf15: pd.DataFrame, tf1h: pd.DataFrame, base_strategy: BaseStrategy, cfg: BacktestEngineConfig, trade_logger=None) -> None:
        # Backtesting library expects OHLCV columns named 'Open','High','Low','Close','Volume'
        def _normalize(df: pd.DataFrame) -> pd.DataFrame:
            df = df.copy()
            # map lower-case names to Backtesting expected names
            colmap = {}
            for c in df.columns:
                cl = c.lower()
                if cl == "open":
                    colmap[c] = "Open"
                elif cl == "high":
                    colmap[c] = "High"
                elif cl == "low":
                    colmap[c] = "Low"
                elif cl == "close":
                    colmap[c] = "Close"
                elif cl == "volume":
                    colmap[c] = "Volume"
            df = df.rename(columns=colmap)
            # ensure index is datetime and sorted
            df.index = pd.to_datetime(df.index)
            return df.sort_index()

        self.tf15 = _normalize(tf15)
        self.tf1h = _normalize(tf1h)
        self.base_strategy = base_strategy
        self.cfg = cfg
        self.trade_logger = trade_logger or append_trade

    def run(self) -> None:
        logger.info("Starting backtest for %s with capital=%s", self.cfg.symbol, self.cfg.initial_capital)

        bt = Backtest(self.tf15, EngineStrategy, cash=self.cfg.initial_capital, commission=0.0,
                      exclusive_orders=True)

        # Run with params: pass references to base_strategy, tf1h and symbol
        stats = bt.run(base_strategy=self.base_strategy, tf1h=self.tf1h, symbol=self.cfg.symbol, trade_logger=self.trade_logger)

        logger.info("Backtest finished. Trades logged to backtest_trades.csv")
        return stats
