import os
import logging
from dotenv import load_dotenv

load_dotenv()

# Load API credentials from environment (do NOT commit real keys to this repo).
# Use the .env file locally (copy .env.sample -> .env) or set env vars in your environment.
API_KEY = os.getenv("API_KEY", "REPLACE_WITH_YOUR_TESTNET_API_KEY")
API_SECRET = os.getenv("API_SECRET", "REPLACE_WITH_YOUR_TESTNET_API_SECRET")

# which symbol we trade on
SYMBOL = os.getenv("SYMBOL", "BTCUSDT")

# Execution mode: DRY_RUN | PAPER | LIVE
# - DRY_RUN: no REST calls, sizing & signals only (safe)
# - PAPER: simulate fills locally, maintain virtual balance, log to paper_trades.csv
# - LIVE: use Binance Testnet (requires API_KEY/API_SECRET)
EXECUTION_MODE = os.getenv("EXECUTION_MODE", "DRY_RUN")

# Initial virtual balance used for PAPER and DRY_RUN sizing (quote asset, e.g., USDT)
INITIAL_BALANCE = float(os.getenv("INITIAL_BALANCE", "100000"))

# Safety check: warn if running LIVE but keys look like placeholders
if EXECUTION_MODE == "LIVE" and (API_KEY.startswith("REPLACE") or API_SECRET.startswith("REPLACE")):
	logging.warning("EXECUTION_MODE=LIVE but API_KEY/API_SECRET appear to be placeholders. Set real Testnet keys in .env or environment variables.")


