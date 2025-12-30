"""Entry point to run the backtest.

Usage:
  python main_backtest.py --csv15 PATH_TO_15M.csv --csv1h PATH_TO_1H.csv

If CSVs are not provided, a small deterministic synthetic dataset will be
generated for demonstration purposes.
"""
from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta

import pandas as pd

from config import SYMBOL
from execution.backtest_engine import BacktestEngine, BacktestEngineConfig
from strategy.base_strategy import BaseStrategy
from utils.trade_logger import append_trade


logger = logging.getLogger("backtest")


def load_ohlcv_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path, parse_dates=["timestamp"]) if path else pd.DataFrame()
    if df.empty:
        raise ValueError(f"No data loaded from {path}")
    df = df.set_index("timestamp").sort_index()
    # Normalize column names
    cols = {c.lower(): c for c in df.columns}
    df = df.rename(columns={cols.get("open"): "open", cols.get("high"): "high", cols.get("low"): "low", cols.get("close"): "close", cols.get("volume"): "volume"})
    return df


def generate_synthetic_data() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Generate deterministic 15m and 1h data for a period long enough to
    initialize longer EMAs (e.g., EMA200 on 1h requires ~200 1h bars).
    Default generates 10 days of 15m bars (10*24*4 = 960 bars).
    """
    # 10 days of 15m bars (sufficient to seed 1h EMA200)
    start = datetime(2020, 1, 1, 0, 0)
    days = 10
    periods_15m = days * 24 * 4  # 15m bars per day
    idx15 = [start + timedelta(minutes=15 * i) for i in range(periods_15m)]

    # Create a price series with a mild upward trend and sinusoidal variation
    # to encourage EMA crossovers and realistic-looking swings.
    base = 100.0
    trend_per_bar = 0.001  # small upward drift per 15m bar
    import math

    prices = [base + trend_per_bar * i + 0.5 * math.sin(2 * math.pi * i / 96) for i in range(periods_15m)]

    df15 = pd.DataFrame({
        "open": prices,
        "high": [p + 0.05 for p in prices],
        "low": [p - 0.05 for p in prices],
        "close": prices,
        "volume": [1.0 for _ in prices],
    }, index=pd.to_datetime(idx15))

    # 1h candles by resampling
    df1h = df15.resample("1H").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})

    # Make sure index name is timestamp (consistent with loader)
    df15.index.name = "timestamp"
    df1h.index.name = "timestamp"

    return df15, df1h


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    p = argparse.ArgumentParser()
    p.add_argument("--csv15", type=str, default="")
    p.add_argument("--csv1h", type=str, default="")
    p.add_argument("--capital", type=float, default=100000.0)
    args = p.parse_args()

    if args.csv15 and args.csv1h:
        df15 = load_ohlcv_csv(args.csv15)
        df1h = load_ohlcv_csv(args.csv1h)
    else:
        logger.info("No CSVs provided — generating deterministic synthetic data for demonstration")
        df15, df1h = generate_synthetic_data()

    # Backtest
    base = BaseStrategy()
    cfg = BacktestEngineConfig(initial_capital=args.capital, symbol=SYMBOL)

    engine = BacktestEngine(df15, df1h, base, cfg)
    stats = engine.run()

    logger.info("Backtest completed. Stats summary: %s", stats)


if __name__ == "__main__":
    main()
