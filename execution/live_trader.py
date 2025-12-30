"""Live trading implementation that mirrors the backtest flow using Binance Testnet.

Execution flow (summary):
    1) On each closed 1h candle: call strategy.on_candle_close('1h', candle) to
         maintain trend filter state.
    2) On each closed 15m candle: call strategy.on_candle_close('15m', candle)
         and then run entry/exit checks:
             - If no open position: call check_entry_signal() and, if signalled,
                 attempt entry (sized via calculate_position_size).
             - If position open: call check_exit_signal(current_price) and exit if
                 signalled.

Modes:
    - DRY_RUN: no REST calls, no fills. Process candles, generate signals,
        compute sizing, and log intended actions only.
    - PAPER: no REST calls. Simulate immediate fills at candle close, maintain
        virtual quote balance, and log trades to `paper_trades.csv`.
    - LIVE: use Binance Testnet REST, enforce symbol filters from exchangeInfo,
        and place market orders (Testnet).

Safety guarantees:
    - No strategy code is modified; logic is a black box used as-is.
    - Only closed candles are used and candles are de-duplicated by timestamp.
    - Duplicate orders are prevented via an `order_in_flight` flag (best-effort).
    - REST calls are not performed in DRY_RUN/PAPER modes.

This module only adds logging and guard checks; it does not change strategy
logic or backtest behavior.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from datetime import datetime
from decimal import Decimal, getcontext, ROUND_DOWN
from typing import Optional

import requests
import pandas as pd

from strategy.base_strategy import BaseStrategy
from utils.trade_logger import append_live_trade, append_paper_trade

from config import API_KEY, API_SECRET, SYMBOL, EXECUTION_MODE, INITIAL_BALANCE

logger = logging.getLogger(__name__)


BASE_URL = "https://testnet.binance.vision"


def _sign(params: dict, secret: str) -> str:
    query = "&".join([f"{k}={params[k]}" for k in sorted(params)])
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


def _build_query_string(params: dict) -> str:
    """Return a canonical query string built from params with keys sorted.

    Values are taken as-is (strings or numbers) so callers should ensure
    deterministic string formatting before calling this helper.
    """
    return "&".join([f"{k}={params[k]}" for k in sorted(params)])


class LiveTrader:
    def __init__(self, symbol: str, api_key: str, api_secret: str, strategy: BaseStrategy, poll_interval: float = 30.0) -> None:
        self.symbol = symbol
        self.api_key = api_key
        self.api_secret = api_secret
        self.strategy = strategy
        self.session = requests.Session()
        self.session.headers.update({"X-MBX-APIKEY": self.api_key})
        self.poll_interval = float(poll_interval)

        # last processed close times (ms)
        self._last_15m_close: Optional[int] = None
        self._last_1h_close: Optional[int] = None

        # live position tracking (quantity in base asset units)
        self.live_position: Optional[dict] = None
        # flag to prevent duplicate orders in-flight
        self.order_in_flight: bool = False

        # exchange symbol filters (populated at startup only for LIVE)
        # LOT_SIZE: minQty, maxQty, stepSize
        # PRICE_FILTER: tickSize
        # MIN_NOTIONAL: minNotional
        self.filters: dict = {}
        # Decimal context
        getcontext().prec = 18

        # Execution mode (DRY_RUN, PAPER, LIVE)
        self.mode = EXECUTION_MODE
        logger.info("Execution mode: %s", self.mode)
        # invariant startup logs
        logger.info("Symbol: %s", self.symbol)
        logger.info("Strategy class: %s", type(self.strategy).__name__)
        logger.info("Candle intervals: 1h, 15m")
        if self.mode == "PAPER":
            logger.info("INITIAL_BALANCE (paper): %s", INITIAL_BALANCE)

        # For LIVE mode, load symbol filters from exchangeInfo. For PAPER/DRY_RUN we skip REST calls.
        if self.mode == "LIVE":
            try:
                self._load_symbol_filters()
                # attempt to sync server time to avoid timestamp skew signature failures
                try:
                    self._sync_time()
                except Exception:
                    logger.exception("Time sync failed; continuing with local time (may cause signature errors)")
            except Exception:
                logger.exception("Failed to load symbol filters; live trading may fail orders")
        else:
            logger.info("Skipping exchangeInfo fetch in %s mode (no REST)", self.mode)

        # PAPER mode: virtual balance & position
        self.paper_balance = Decimal(str(INITIAL_BALANCE)) if self.mode == "PAPER" else Decimal("0")
        self.paper_position: Optional[dict] = None

        # Test kline lists for non-LIVE modes (set via set_test_klines_from_dfs)
        self._use_test_klines = False
        self._test_klines_15: list = []
        self._test_klines_1h: list = []
        # server time offset (ms) to correct local clock skew
        self._time_offset_ms = 0

    def _sync_time(self) -> None:
        """Query exchange server time and record offset from local clock."""
        url = f"{BASE_URL}/api/v3/time"
        r = self.session.get(url, timeout=10)
        r.raise_for_status()
        server = int(r.json().get("serverTime"))
        local = int(time.time() * 1000)
        self._time_offset_ms = server - local
        logger.info("Time synced with server: server=%s local=%s offset_ms=%s", server, local, self._time_offset_ms)

    # -------------------- Market data --------------------
    def _get_klines(self, interval: str, limit: int = 500) -> list:
        # Prevent accidental REST calls in non-LIVE modes
        if self.mode != "LIVE":
            logger.error("REST klines request attempted in %s mode; returning empty list", self.mode)
            return []

        url = f"{BASE_URL}/api/v3/klines"
        params = {"symbol": self.symbol, "interval": interval, "limit": limit}
        r = self.session.get(url, params=params, timeout=10)
        r.raise_for_status()
        return r.json()

    # -------------------- Exchange Info / Filters --------------------
    def _load_symbol_filters(self) -> None:
        """Fetch exchangeInfo and parse relevant filters for the configured symbol."""
        if self.mode != "LIVE":
            logger.error("Attempt to fetch exchangeInfo in non-LIVE mode (%s); skipping", self.mode)
            return

        url = f"{BASE_URL}/api/v3/exchangeInfo"
        r = self.session.get(url, params={"symbol": self.symbol}, timeout=10)
        r.raise_for_status()
        data = r.json()
        symbols = data.get("symbols", [])
        if not symbols:
            raise ValueError("No symbol information returned from exchangeInfo")
        s = symbols[0]
        f = {}
        for filt in s.get("filters", []):
            t = filt.get("filterType")
            if t == "LOT_SIZE":
                f["minQty"] = Decimal(filt.get("minQty"))
                f["maxQty"] = Decimal(filt.get("maxQty"))
                f["stepSize"] = Decimal(filt.get("stepSize"))
            elif t == "PRICE_FILTER":
                f["tickSize"] = Decimal(filt.get("tickSize"))
            elif t == "MIN_NOTIONAL":
                f["minNotional"] = Decimal(filt.get("minNotional"))

        self.filters = f
        logger.info("Loaded symbol filters for %s: %s", self.symbol, self.filters)

    def _round_down(self, value: Decimal, step: Decimal) -> Decimal:
        if step == 0:
            return value
        # compute number of steps
        steps = (value / step).to_integral_value(rounding=ROUND_DOWN)
        return steps * step

    def _normalize_quantity(self, qty: float) -> Decimal:
        dqty = Decimal(str(qty))
        step = self.filters.get("stepSize")
        if step is None:
            return dqty
        q = self._round_down(dqty, step)
        return q

    def _check_order_constraints(self, qty: Decimal, quote_qty: Decimal) -> tuple[bool, str]:
        # checks for minQty, maxQty, minNotional
        min_qty = self.filters.get("minQty")
        max_qty = self.filters.get("maxQty")
        min_not = self.filters.get("minNotional")

        if min_qty is not None and qty < min_qty:
            return False, f"qty {qty} < minQty {min_qty}"
        if max_qty is not None and qty > max_qty:
            return False, f"qty {qty} > maxQty {max_qty}"
        if min_not is not None and quote_qty < min_not:
            return False, f"notional {quote_qty} < minNotional {min_not}"
        return True, "ok"

    def _process_1h_candles(self) -> None:
        if self.mode != "LIVE" and self._use_test_klines:
            now_ms = int(time.time() * 1000)
            for k in self._test_klines_1h:
                open_time, open_p, high_p, low_p, close_p, volume, close_time = k
                if close_time is None:
                    continue
                if close_time > now_ms:
                    continue
                if self._last_1h_close is not None and close_time <= self._last_1h_close:
                    continue
                candle = {
                    "timestamp": datetime.utcfromtimestamp(close_time / 1000.0),
                    "open": float(open_p),
                    "high": float(high_p),
                    "low": float(low_p),
                    "close": float(close_p),
                    "volume": float(volume),
                }
                logger.info("Test Candle received -> 1h -> %s", candle["timestamp"])
                self.strategy.on_candle_close("1h", candle)
                self._last_1h_close = close_time
        elif self.mode == "LIVE":
            klines = self._get_klines("1h", limit=500)
            now_ms = int(time.time() * 1000)
            for k in klines:
                open_time, open_p, high_p, low_p, close_p, volume, close_time, *_ = k
                    # Only process closed candles whose close_time <= now
                if close_time > now_ms:
                    continue
                if self._last_1h_close is not None and close_time <= self._last_1h_close:
                    continue

                candle = {
                    "timestamp": datetime.utcfromtimestamp(close_time / 1000.0),
                    "open": float(open_p),
                    "high": float(high_p),
                    "low": float(low_p),
                    "close": float(close_p),
                    "volume": float(volume),
                }
                logger.info("Candle received -> 1h -> %s", candle["timestamp"])
                self.strategy.on_candle_close("1h", candle)
                self._last_1h_close = close_time
        else:
            logger.debug("No test 1h klines set; skipping 1h processing in %s mode", self.mode)

    def _process_15m_candles(self) -> None:
        # Processing for non-LIVE modes with test klines
        if self.mode != "LIVE" and self._use_test_klines:
            now_ms = int(time.time() * 1000)
            for k in self._test_klines_15:
                open_time, open_p, high_p, low_p, close_p, volume, close_time = k
                if close_time is None:
                    continue
                if close_time > now_ms:
                    continue
                if self._last_15m_close is not None and close_time <= self._last_15m_close:
                    continue

                candle = {
                    "timestamp": datetime.utcfromtimestamp(close_time / 1000.0),
                    "open": float(open_p),
                    "high": float(high_p),
                    "low": float(low_p),
                    "close": float(close_p),
                    "volume": float(volume),
                }
                logger.info("Test Candle received -> 15m -> %s", candle["timestamp"])
                self.strategy.on_candle_close("15m", candle)

                # DRY_RUN: log intent and rollback strategy state
                if self.mode == "DRY_RUN":
                    if self.strategy.position is None:
                        signal = self.strategy.check_entry_signal()
                        if signal is not None:
                            entry_price = signal["entry_price"]
                            stop_distance = abs(entry_price - signal["stop_loss"])
                            try:
                                qty = self.strategy.calculate_position_size(float(INITIAL_BALANCE), stop_distance)
                            except Exception:
                                logger.exception("Failed to calculate position size in DRY_RUN")
                                qty = 0.0
                            logger.info("DRY_RUN would place %s %s @%s qty=%s", signal["side"], self.symbol, entry_price, qty)
                            try:
                                self.strategy.position = None
                                self.strategy._last_entry_signal_time = None
                            except Exception:
                                logger.exception("Failed to rollback strategy state after DRY_RUN intent")

                # PAPER: simulate immediate fills at candle close
                if self.mode == "PAPER":
                    # ENTRY
                    if self.strategy.position is None and self.paper_position is None:
                        signal = self.strategy.check_entry_signal()
                        if signal is not None:
                            entry_price = signal["entry_price"]
                            stop_distance = abs(entry_price - signal["stop_loss"])
                            try:
                                qty = self.strategy.calculate_position_size(float(self.paper_balance), stop_distance)
                            except Exception:
                                logger.exception("Failed to calculate position size in PAPER")
                                qty = 0.0
                            qty = float(qty)
                            if qty <= 0:
                                logger.warning("PAPER: non-positive qty=%s; skipping simulated entry", qty)
                                try:
                                    self.strategy.position = None
                                    self.strategy._last_entry_signal_time = None
                                except Exception:
                                    logger.exception("Failed to rollback strategy state in PAPER")
                            else:
                                fill_price = candle["close"]
                                filled_qty = qty
                                notional = Decimal(str(filled_qty)) * Decimal(str(fill_price))
                                self.paper_balance -= notional
                                self.paper_position = {
                                    "side": signal["side"],
                                    "entry_price": float(fill_price),
                                    "quantity": float(filled_qty),
                                    "entry_time": candle["timestamp"],
                                }
                                logger.info("PAPER position opened: %s", self.paper_position)

                    # EXIT
                    if self.paper_position is not None:
                        current_price = candle["close"]
                        should_exit = self.strategy.check_exit_signal(current_price)
                        if should_exit:
                            logger.info("PAPER Exit simulated at %s", current_price)
                            entry = self.paper_position
                            qty = entry["quantity"]
                            exit_price = current_price
                            notional = Decimal(str(qty)) * Decimal(str(exit_price))
                            self.paper_balance += notional
                            trade = {
                                "timestamp": datetime.utcnow(),
                                "symbol": self.symbol,
                                "side": entry["side"],
                                "entry_price": entry["entry_price"],
                                "exit_price": float(exit_price),
                                "quantity": qty,
                            }
                            append_paper_trade(trade)
                            logger.info("PAPER trade logged: %s", trade)
                            self.paper_position = None

                self._last_15m_close = close_time

        # LIVE mode: actual REST klines & orders
        elif self.mode == "LIVE":
            klines = self._get_klines("15m", limit=500)
            now_ms = int(time.time() * 1000)
            for k in klines:
                open_time, open_p, high_p, low_p, close_p, volume, close_time, *_ = k
                # Only closed candles
                if close_time > now_ms:
                    continue
                if self._last_15m_close is not None and close_time <= self._last_15m_close:
                    continue

                candle = {
                    "timestamp": datetime.utcfromtimestamp(close_time / 1000.0),
                    "open": float(open_p),
                    "high": float(high_p),
                    "low": float(low_p),
                    "close": float(close_p),
                    "volume": float(volume),
                }
                logger.info("Candle received -> 15m -> %s", candle["timestamp"])
                self.strategy.on_candle_close("15m", candle)

                # ENTRY
                if self.strategy.position is None and self.live_position is None:
                    signal = self.strategy.check_entry_signal()
                    if signal is not None:
                        logger.info("Entry signal detected: %s", signal)
                        entry_price = signal["entry_price"]
                        # Guard: do not attempt entry while an order is in flight
                        if self.order_in_flight:
                            logger.warning("Entry attempted while order_in_flight=True; skipping entry and rolling back strategy internal state")
                            try:
                                self.strategy.position = None
                                self.strategy._last_entry_signal_time = None
                            except Exception:
                                logger.exception("Failed to rollback strategy internal state after order_in_flight guard")
                            continue
                        stop_distance = abs(entry_price - signal["stop_loss"])

                        equity = self._get_quote_balance()
                        try:
                            qty = self.strategy.calculate_position_size(equity, stop_distance)
                        except Exception:
                            logger.exception("Failed to calculate position size")
                            qty = 0.0

                        qty = float(qty)
                        if qty <= 0:
                            logger.warning("Calculated non-positive qty=%s; skipping live entry", qty)
                            try:
                                self.strategy.position = None
                                self.strategy._last_entry_signal_time = None
                            except Exception:
                                logger.exception("Failed to rollback strategy internal state")
                            continue
                        else:
                            side = signal["side"]
                            order = self._place_market_order(side, qty, price=entry_price)
                            if order is not None:
                                fill_price, filled_qty = self._extract_fill(order)
                                logger.info("Order filled: side=%s qty=%s price=%s", side, filled_qty, fill_price)
                                self.live_position = {
                                    "side": side,
                                    "entry_price": float(fill_price),
                                    "quantity": float(filled_qty),
                                    "entry_time": candle["timestamp"],
                                }
                            else:
                                logger.warning("Order was not placed (constraints or in-flight); rolling back strategy internal position")
                                try:
                                    self.strategy.position = None
                                    self.strategy._last_entry_signal_time = None
                                except Exception:
                                    logger.exception("Failed to rollback strategy position state after failed live order")

                # EXIT
                if self.live_position is not None:
                    current_price = candle["close"]
                    should_exit = self.strategy.check_exit_signal(current_price)
                    if should_exit:
                        logger.info("Exit signal detected. Executing exit @%s", current_price)
                        # guard: ensure a live position still exists
                        if self.live_position is None:
                            logger.warning("Exit attempted but no live position exists; skipping")
                            continue

                        side = "SELL" if self.live_position["side"] == "LONG" else "BUY"
                        qty = self.live_position["quantity"]
                        if qty <= 0:
                            logger.warning("Exit attempted with non-positive quantity=%s; skipping", qty)
                            continue

                        order = self._place_market_order(side, qty, price=current_price)
                        if order is not None:
                            fill_price, filled_qty = self._extract_fill(order)
                            logger.info("Exit filled: side=%s qty=%s price=%s", side, filled_qty, fill_price)

                            trade = {
                                "timestamp": datetime.utcnow(),
                                "symbol": self.symbol,
                                "side": self.live_position["side"],
                                "entry_price": self.live_position["entry_price"],
                                "exit_price": float(fill_price),
                                "quantity": self.live_position["quantity"],
                            }
                            append_live_trade(trade)
                            self.live_position = None

                self._last_15m_close = close_time
        else:
            logger.debug("No test 15m klines set; skipping 15m processing in %s mode", self.mode)
    def _get_quote_balance(self) -> float:
        # In LIVE mode, query account. In PAPER/DRY_RUN, use virtual INITIAL_BALANCE or paper_balance.
        if self.mode != "LIVE":
            if self.mode == "PAPER":
                return float(self.paper_balance)
            # DRY_RUN: return configured INITIAL_BALANCE for sizing
            return float(INITIAL_BALANCE)

        # infer quote asset from symbol (e.g., BTCUSDT -> USDT)
        quote = self.symbol[-4:] if self.symbol.endswith("USDT") else self.symbol[-3:]
        url = f"{BASE_URL}/api/v3/account"
        ts = int(time.time() * 1000 + self._time_offset_ms)
        params = {"timestamp": str(ts)}
        # build canonical query and sign it, then append signature explicitly to URL
        query = _build_query_string(params)
        sig = _sign(params, self.api_secret)
        req_url = f"{url}?{query}&signature={sig}"
        logger.debug("Account request url (signed): %s", req_url)
        r = self.session.get(req_url, timeout=10)
        r.raise_for_status()
        data = r.json()
        for bal in data.get("balances", []):
            if bal.get("asset") == quote:
                free = float(bal.get("free", 0.0))
                locked = float(bal.get("locked", 0.0))
                return free + locked
        return 0.0

    def _place_market_order(self, side: str, quantity: float, price: float | None = None) -> Optional[dict]:
        """Place market order with behavior depending on execution mode.

        DRY_RUN: log intent, do not place.
        PAPER: simulate immediate fill and return a fake order response.
        LIVE: perform real REST order with normalization and filters.
        """
        if self.mode == "DRY_RUN":
            logger.info("DRY_RUN: would place market order -> %s %s qty=%s price=%s", side, self.symbol, quantity, price)
            return None

        if self.mode == "PAPER":
            # Simulate immediate fill at provided price (or 0 if not provided)
            fill_price = float(price) if price is not None else 0.0
            filled_qty = float(quantity)
            resp = {
                "fills": [{"qty": str(filled_qty), "price": str(fill_price)}],
                "executedQty": str(filled_qty),
            }
            logger.info("PAPER: simulated market order filled -> %s", resp)
            return resp

        # LIVE mode: enforce order_in_flight guard and perform REST order
        if self.order_in_flight:
            logger.warning("Order already in-flight; skipping new order for %s %s", side, quantity)
            return None

        url = f"{BASE_URL}/api/v3/order"

        self.order_in_flight = True
        try:
            base_qty = Decimal(str(quantity))
            use_quote = False
            quote_qty = Decimal("0")

            is_usdt = self.symbol.endswith("USDT")
            # If price known and pair is USDT-based, try quoteOrderQty path
            if price is not None and is_usdt and self.filters:
                quote_qty = base_qty * Decimal(str(price))
                # try to use quoteOrderQty if it satisfies minNotional
                min_not = self.filters.get("minNotional")
                if min_not is None or quote_qty >= min_not:
                    # prepare quote rounded down to 2 decimals (USDT usually 2 dp)
                    qstep = Decimal("0.01")
                    rounded_quote = self._round_down(quote_qty, qstep)
                    implied_base = (rounded_quote / Decimal(str(price))) if price else Decimal("0")
                    # ensure implied base respects LOT_SIZE
                    norm_base = self._normalize_quantity(float(implied_base))
                    q_after = (norm_base * Decimal(str(price)))
                    ok, reason = self._check_order_constraints(norm_base, q_after)
                    if ok and rounded_quote > 0:
                        use_quote = True
                        final_quote = rounded_quote
                        logger.info("Using quoteOrderQty path: requested quote=%s normalized_quote=%s implied_base=%s", quote_qty, final_quote, norm_base)
                    else:
                        logger.info("quoteOrderQty rejected: %s; will try base qty path", reason)

            # Map strategy side ('LONG'|'SHORT') to REST 'BUY'|'SELL'
            rest_side = side
            if side == "LONG":
                rest_side = "BUY"
            elif side == "SHORT":
                rest_side = "SELL"

            if use_quote:
                # Place market order with quoteOrderQty
                ts = int(time.time() * 1000 + self._time_offset_ms)
                params = {
                    "symbol": self.symbol,
                    "side": rest_side,
                    "type": "MARKET",
                    # use string formatting to ensure deterministic signature
                    "quoteOrderQty": str(final_quote),
                    "timestamp": str(ts),
                }
                query = _build_query_string(params)
                sig = _sign(params, self.api_secret)
                req_url = f"{url}?{query}&signature={sig}"
                logger.info("Placing market order -> symbol=%s side=%s quoteOrderQty=%s", self.symbol, rest_side, final_quote)
                logger.debug("Order request url (signed): %s", req_url)
                r = self.session.post(req_url, timeout=10)
                r.raise_for_status()
                logger.info("Order placement response: %s", r.text)
                return r.json()

            # Base qty path: normalize quantity to stepSize and check constraints
            norm_qty = self._normalize_quantity(float(base_qty))
            # compute quote notional if price available
            quote_not = (norm_qty * Decimal(str(price))) if price is not None else Decimal("0")
            ok, reason = self._check_order_constraints(norm_qty, quote_not)
            if not ok:
                logger.warning("Order rejected by symbol filters: %s; qty=%s quote=%s", reason, norm_qty, quote_not)
                return None

            ts = int(time.time() * 1000 + self._time_offset_ms)
            params = {
                "symbol": self.symbol,
                "side": rest_side,
                "type": "MARKET",
                # use string to avoid float formatting differences between signing and requests
                "quantity": str(norm_qty),
                "timestamp": str(ts),
            }
            # build canonical query and sign it (send signed query in URL to ensure exact match)
            query = _build_query_string(params)
            sig = _sign(params, self.api_secret)
            req_url = f"{url}?{query}&signature={sig}"
            logger.info("Placing market order -> symbol=%s side=%s quantity=%s (normalized)", self.symbol, rest_side, norm_qty)
            logger.debug("Order request url (signed): %s", req_url)
            r = self.session.post(req_url, timeout=10)
            r.raise_for_status()
            logger.info("Order placement response: %s", r.text)
            return r.json()
        except Exception as e:
            # Try to include HTTP response body when available for debugging
            resp_text = None
            try:
                resp_text = r.text
            except Exception:
                resp_text = None
            logger.exception("Order placement failed for %s %s; response=%s; err=%s", side, quantity, resp_text, e)
            return None
        finally:
            self.order_in_flight = False

    # -------------------- Test kline feeding --------------------
    def set_test_klines_from_dfs(self, df15, df1h) -> None:
        """Provide test klines from pandas DataFrames for DRY_RUN and PAPER modes.

        DataFrames must have datetime index and columns: open, high, low, close, volume
        """
        self._test_klines_15 = []
        self._test_klines_1h = []

        if df15 is not None and not df15.empty:
            for ts, row in df15.iterrows():
                close_time = int(pd.Timestamp(ts).timestamp() * 1000)
                self._test_klines_15.append((int(pd.Timestamp(ts).timestamp() * 1000), row["open"], row["high"], row["low"], row["close"], row.get("volume", 0.0), close_time))

        if df1h is not None and not df1h.empty:
            for ts, row in df1h.iterrows():
                close_time = int(pd.Timestamp(ts).timestamp() * 1000)
                self._test_klines_1h.append((int(pd.Timestamp(ts).timestamp() * 1000), row["open"], row["high"], row["low"], row["close"], row.get("volume", 0.0), close_time))

        self._use_test_klines = True

    def _extract_fill(self, order_resp: dict) -> tuple[float, float]:
        # Try to determine filled quantity and average price
        fills = order_resp.get("fills") or []
        if fills:
            total_qty = sum(float(f.get("qty", 0)) for f in fills)
            total_trade = sum(float(f.get("qty", 0)) * float(f.get("price", 0)) for f in fills)
            avg_price = total_trade / total_qty if total_qty else float(order_resp.get("cummulativeQuoteQty", 0)) / total_qty if total_qty else float(order_resp.get("fills")[0].get("price", 0))
            return float(avg_price), float(total_qty)
        # Fallback: use executedQty and price
        executed = float(order_resp.get("executedQty", 0))
        # If no fills, use price from trade (may be 0)
        price = float(order_resp.get("fills", [{}])[0].get("price", 0) or 0)
        return price, executed

    # -------------------- Run loop --------------------
    def run(self, iterations: Optional[int] = None) -> None:
        logger.info("Starting LiveTrader for %s (Testnet)", self.symbol)
        i = 0
        while True:
            try:
                self._process_1h_candles()
                self._process_15m_candles()
            except Exception:
                logger.exception("Error in live loop; continuing")

            i += 1
            if iterations is not None and i >= iterations:
                break
            time.sleep(self.poll_interval)
