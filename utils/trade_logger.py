"""Simple trade logger for backtests.

Appends completed trades to a CSV file `backtest_trades.csv` with fields:
timestamp,symbol,side,entry_price,exit_price,quantity,source

This module is intentionally minimal and deterministic.
"""
from __future__ import annotations

import csv
import os
from datetime import datetime
from typing import Dict, Any


DEFAULT_FILE = os.path.join(os.getcwd(), "backtest_trades.csv")
LIVE_DEFAULT_FILE = os.path.join(os.getcwd(), "live_trades.csv")
_HEADER = ["timestamp", "symbol", "side", "entry_price", "exit_price", "quantity", "source"]


def append_trade(trade: Dict[str, Any], file_path: str | None = None, source: str = "BACKTEST") -> None:
    """Append a completed trade to CSV.

    Parameters
    - trade: dict with keys timestamp (datetime), symbol, side, entry_price,
      exit_price, quantity
    - file_path: optional path to CSV file (defaults to backtest file)
    - source: string to write into the 'source' column (default 'BACKTEST')
    """
    path = file_path or DEFAULT_FILE
    write_header = not os.path.exists(path)

    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(_HEADER)

        ts = trade.get("timestamp")
        if isinstance(ts, datetime):
            ts = ts.isoformat()

        row = [
            ts,
            trade.get("symbol"),
            trade.get("side"),
            float(trade.get("entry_price")),
            float(trade.get("exit_price")),
            float(trade.get("quantity")),
            source,
        ]
        writer.writerow(row)


def append_live_trade(trade: Dict[str, Any], file_path: str | None = None) -> None:
    """Append a live-trade row to `live_trades.csv` with source='LIVE'."""
    path = file_path or LIVE_DEFAULT_FILE
    append_trade(trade, file_path=path, source="LIVE")


def append_paper_trade(trade: Dict[str, Any], file_path: str | None = None) -> None:
    """Append a paper-trade row to `paper_trades.csv` with source='PAPER'."""
    path = file_path or os.path.join(os.getcwd(), "paper_trades.csv")
    append_trade(trade, file_path=path, source="PAPER")
