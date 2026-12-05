# Elite Trader v10 — CI test mirror

This is a **public, isolated CI test mirror**, not a release or runnable trading application.

## Scope
- Contains only the v10 paper-accounting, risk, execution-simulation, public market-data adapter, paper-engine source, and their automated tests.
- No exchange API credentials, account data, trade history, live configuration, backups, or original repository history are included.
- The engine is paper-only. The execution simulator has no exchange order-submission interface.

## Run tests
```bash
python -m unittest -v tests_v10_accounting tests_v10_risk tests_v10_execution tests_v10_engine tests_v10_market_data tests_v10_no_live_orders
```

Passing CI validates only these isolated unit tests. It does not establish profitability, production readiness, full v9.1 integration, or end-to-end operation.
