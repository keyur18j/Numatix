"""Main entrypoint for running the live trader.

Execution flow (summary):
    - Uses the same deterministic `BaseStrategy` as backtests.
    - Feeds 1h and 15m candles into `LiveTrader`, which mirrors the backtest
        flow: 1h -> 15m -> entry -> exit.

Modes:
    - DRY_RUN: process candles and signals only; no REST calls or fills.
    - PAPER: simulate fills and maintain virtual balance; log trades to
        `paper_trades.csv`.
    - LIVE: use Binance Testnet REST for market orders (requires API keys).

Safety guarantees:
    - Strategy logic is unchanged and treated as a black box.
    - Duplicate candles are not processed; orders are only placed at candle
        close; duplicate orders prevented with lightweight in-flight guard.
"""
from __future__ import annotations

import argparse
import logging

from config import API_KEY, API_SECRET, SYMBOL, EXECUTION_MODE, INITIAL_BALANCE
from execution.live_trader import LiveTrader
from strategy.base_strategy import BaseStrategy
from main_backtest import generate_synthetic_data


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser()
    p.add_argument("--poll", type=float, default=30.0, help="Poll interval in seconds")
    p.add_argument("--iterations", type=int, default=0, help="Number of poll iterations to run (0 = infinite)")
    args = p.parse_args()

    logging.info("Execution mode: %s", EXECUTION_MODE)
    logging.info("Symbol: %s", SYMBOL)
    logging.info("Candle intervals: 1h, 15m")
    if EXECUTION_MODE == "PAPER":
        logging.info("INITIAL_BALANCE (paper): %s", INITIAL_BALANCE)

    # Safety: LIVE requires explicit mode and API keys
    if EXECUTION_MODE == "LIVE":
        if not API_KEY or not API_SECRET:
            logging.error("LIVE mode requires API_KEY and API_SECRET configured in config.py")
            return

    strategy = BaseStrategy()
    trader = LiveTrader(SYMBOL, API_KEY, API_SECRET, strategy, poll_interval=args.poll)

    # For DRY_RUN and PAPER modes, feed deterministic synthetic candles for safe testing
    if EXECUTION_MODE in ("DRY_RUN", "PAPER"):
        df15, df1h = generate_synthetic_data()
        trader.set_test_klines_from_dfs(df15, df1h)
        logging.info("Loaded synthetic data for %s mode (INITIAL_BALANCE=%s)", EXECUTION_MODE, INITIAL_BALANCE)

    try:
        trader.run(iterations=(args.iterations if args.iterations > 0 else None))
    except KeyboardInterrupt:
        logging.info("Interrupted by user, shutting down")


if __name__ == "__main__":
    main()
