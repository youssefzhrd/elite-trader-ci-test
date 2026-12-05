# Elite Trader v10 — isolated paper-core test mirror

This is a **public, isolated CI test mirror**, not a release or runnable trading application.

## Scope
- Contains only the v10 paper-accounting, risk, execution-simulation, public market-data adapter, paper-engine source, and automated tests.
- No exchange API credentials, account data, trade history, live configuration, backups, or original repository history are included.
- The engine is paper-only. The execution simulator has no exchange order-submission interface.

## Run automated tests
```bash
python -m unittest -v tests_v10_accounting tests_v10_risk tests_v10_execution tests_v10_engine tests_v10_market_data tests_v10_no_live_orders
```

## Run a live Binance market-data paper session on Windows
1. Download and extract this repository ZIP.
2. Double-click `RUN_LIVE_PAPER_SESSION.bat`.
3. Keep the window open for approximately three minutes.
4. Copy the final `LIVE_PAPER_SESSION_REPORT` and any error text for review.

The runner reads public USD-M Futures mark prices, order books, and klines. It creates an isolated temporary $100 paper ledger, runs small **$10 simulated execution probes** on BTCUSDT, ETHUSDT, and SOLUSDT, monitors live marks, closes remaining simulated positions, and reports net PnL, fees, spread, slippage, market-data health, and ledger integrity. It uses no API keys and cannot place real exchange orders.

**Important:** These are controlled execution probes, not signals from a completed strategy bot. This validates live data ingestion and the v10 paper execution/accounting core on the local network. It does not evaluate strategy quality, establish profitability, prove production readiness, or represent the complete Elite Trader application. Never use it to infer that real-money trading is safe.

## CI
Passing CI validates the isolated unit tests and repeated concurrency stress checks only. It does not establish profitability, production readiness, full v9.1 integration, or end-to-end operation.
