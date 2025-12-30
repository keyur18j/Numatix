# Numatix (strategy/backtest/live trader)

This repository contains a deterministic multi-timeframe trading strategy, a backtesting engine, and a live trader that mirrors the backtest behavior using the Binance Testnet.

Key points:
- Use closed candles only (1h and 15m)
- Safe modes: `DRY_RUN`, `PAPER`, and `LIVE` (Testnet)
- Use environment variables for sensitive keys (do NOT commit your real API keys)

Getting started
1. Copy `.env.sample` to `.env` and fill in your Testnet API key/secret:

   cp .env.sample .env
   # then edit `.env` and set API_KEY and API_SECRET

2. Install dependencies (use a venv):

   python -m venv venv; venv\Scripts\Activate; pip install -r requirements.txt

3. Run backtest:

   python main_backtest.py

4. Run live simulator (DRY_RUN or PAPER):

   # change EXECUTION_MODE in .env to DRY_RUN or PAPER or set env var
   python main_live.py --iterations 1

Pushing to GitHub
- Initialize repo: `git init -b main`
- Create a remote repo on GitHub (web UI) or use `gh` CLI: `gh repo create <name> --public --source=. --remote=origin --push`
- Ensure `.env` is in `.gitignore` and never push secrets to the remote. Use GitHub Secrets or environment variables in CI.

Security note
- This repository includes `.env.sample` with placeholder API keys. Do not commit `.env` with real credentials.

If you'd like, I can create the remote GitHub repo for you using the `gh` CLI (requires your authorization) or provide the exact commands to run. 