"""Live Binance public-data paper session for the isolated v10 engine."""
from __future__ import annotations
from datetime import datetime, timezone
from decimal import Decimal
import json, os, tempfile, time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.execution import ExecutionConfig, PaperExecutionSimulator
from elite_trader_v10.market_data import BinanceUsdMMarketData
from elite_trader_v10.paper_engine import PaperTradingEngine
from elite_trader_v10.risk import RiskGovernor, RiskConfig

class BinancePublicRest:
    BASE = "https://fapi.binance.com"
    def _get(self, path, params):
        url = self.BASE + path + "?" + urlencode(params)
        req = Request(url, headers={"User-Agent": "EliteTrader-Paper-Validation/1.0"})
        with urlopen(req, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    def futures_mark_price(self, symbol=None):
        return self._get("/fapi/v1/premiumIndex", {"symbol": symbol} if symbol else {})
    def futures_order_book(self, symbol, limit=20):
        return self._get("/fapi/v1/depth", {"symbol": symbol, "limit": limit})
    def futures_klines(self, symbol, interval="5m", limit=2):
        return self._get("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})

def close_position_if_fresh(
    *, market, engine, symbol, position_id, book, mark_prices, event_id, at=None
):
    """Close only when both mark and order-book channels are currently fresh."""
    close_at = at or datetime.now(timezone.utc)
    if not market.health.can_manage_position(symbol, close_at):
        return None
    return engine.close_position(
        event_id=event_id,
        position_id=position_id,
        book=book,
        mark_prices=mark_prices,
        at=close_at,
    )


def main():
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    duration = int(os.environ.get("ELITE_LIVE_SESSION_SECONDS", "180"))
    if not 60 <= duration <= 600:
        raise ValueError("session duration must be between 60 and 600 seconds")
    market = BinanceUsdMMarketData(client=BinancePublicRest())
    execution = PaperExecutionSimulator(ExecutionConfig(
        taker_fee_rate="0.0005", max_spread_bps="25", max_slippage_bps="50",
        max_book_age_ms=3000, assumed_latency_ms=150, depth_participation_rate="0.25",
    ))
    temp = tempfile.TemporaryDirectory(prefix="elite-v10-live-paper-")
    ledger = AccountingLedger(os.path.join(temp.name, "paper-ledger.sqlite3"),
                              "isolated-live-market-paper-session", "100")
    engine = PaperTradingEngine(ledger, RiskGovernor(RiskConfig()), execution)
    fills, warnings, opened, marks = [], [], [], {}
    started = time.monotonic()
    wall_start = datetime.now(timezone.utc)
    try:
        for symbol in symbols:
            marks[symbol] = market.get_mark_price(symbol)
        # These are controlled execution probes, not strategy-generated signals.
        for symbol in symbols:
            book = market.get_order_book(symbol, limit=20)
            market.get_klines(symbol, interval="5m", limit=2, closed_only=True)
            # Evaluate freshness against a timestamp captured AFTER all fetches.
            # A pre-request timestamp makes freshly fetched data appear to be
            # from the future and correctly fails the non-negative-age guard.
            now = datetime.now(timezone.utc)
            if not market.health.can_open_new_entries(symbol, now):
                warnings.append(f"{symbol}: freshness gate denied entry")
                continue
            marks[symbol] = book.mark_price
            stop = book.asks[0].price * Decimal("0.99")
            result = engine.open_position(
                event_id=f"live-paper-open-{symbol}", position_id=f"live-paper-{symbol}",
                book=book, side="LONG", stop_price=stop, market_data_fresh=True,
                mark_prices=marks, requested_notional="10", at=now,
            )
            if result.accepted:
                opened.append(symbol)
                fills.append({"symbol": symbol, "action": "OPEN", "status": result.fill.status,
                    "qty": str(result.fill.filled_qty), "price": str(result.fill.average_price),
                    "fee": str(result.fill.fee_usdt), "spread_bps": str(result.fill.spread_bps),
                    "slippage_bps": str(result.fill.slippage_bps), "stop": str(stop)})
            else:
                warnings.append(f"{symbol}: entry rejected: {result.reason}")
        if not opened:
            raise RuntimeError("No paper probe entry accepted: " + "; ".join(warnings))

        while time.monotonic() - started < duration:
            try:
                for symbol in symbols:
                    marks[symbol] = market.get_mark_price(symbol)
                snapshot = engine.mark_to_market(marks, market_data_fresh=True)
                for position in list(snapshot["open_positions"]):
                    symbol = position["symbol"]
                    if marks[symbol] <= Decimal(position["stop_price"]):
                        book = market.get_order_book(symbol, limit=20)
                        closed = close_position_if_fresh(
                            market=market, engine=engine, symbol=symbol,
                            position_id=position["position_id"], book=book,
                            mark_prices=marks,
                            event_id=f"live-paper-stop-{symbol}-{int(time.time())}",
                        )
                        if closed is None:
                            warnings.append(
                                f"{symbol}: protective close blocked by stale market data"
                            )
                            continue
                        fills.append({"symbol": symbol, "action": "STOP_CLOSE",
                                      "accepted": closed.accepted, "reason": closed.reason})
                snap = ledger.snapshot(marks)
                print(json.dumps({"elapsed_seconds": int(time.monotonic()-started),
                    "marks": {k: str(v) for k,v in marks.items()},
                    "equity": snap.get("equity"),
                    "open_positions": snap.get("open_position_count")}), flush=True)
            except Exception as exc:
                warnings.append(f"live poll {type(exc).__name__}: {exc}")
                print(f"LIVE_POLL_WARNING: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(5)

        for symbol in opened:
            for attempt in range(3):
                snap = ledger.snapshot(marks)
                pos = next((p for p in snap["open_positions"] if p["symbol"] == symbol), None)
                if pos is None:
                    break
                for other in symbols:
                    marks[other] = market.get_mark_price(other)
                book = market.get_order_book(symbol, limit=20)
                result = close_position_if_fresh(
                    market=market, engine=engine, symbol=symbol,
                    position_id=pos["position_id"], book=book, mark_prices=marks,
                    event_id=f"live-paper-final-close-{symbol}-{attempt}",
                )
                if result is None:
                    warnings.append(
                        f"{symbol}: final close attempt {attempt + 1} blocked by stale market data"
                    )
                    continue
                if result.fill is not None:
                    fills.append({"symbol": symbol, "action": "FINAL_CLOSE",
                        "status": result.fill.status, "qty": str(result.fill.filled_qty),
                        "price": str(result.fill.average_price), "fee": str(result.fill.fee_usdt),
                        "spread_bps": str(result.fill.spread_bps),
                        "slippage_bps": str(result.fill.slippage_bps)})
                if not result.accepted:
                    warnings.append(f"{symbol}: final close rejected: {result.reason}")

        final = ledger.snapshot(marks)
        report = {
            "mode": "LIVE_PUBLIC_MARKET_DATA_PAPER_EXECUTION_ONLY",
            "session_seconds": round(time.monotonic()-started, 2),
            "started_at": wall_start.isoformat(), "symbols": list(symbols),
            "accepted_entries": opened, "fills": fills,
            "initial_balance": final["initial_balance"], "cash": final["cash"],
            "realized_net_pnl": final["realized_net_pnl"],
            "unrealized_net_pnl": final["unrealized_net_pnl"],
            "total_pnl": final["total_pnl"], "total_fees": final["total_fees"],
            "equity": final["equity"], "open_position_count": final["open_position_count"],
            "accounting_complete": final["accounting_complete"],
            "ledger_integrity": ledger.verify_integrity(),
            "market_data_health": {s: market.health.snapshot(s) for s in symbols},
            "warnings": warnings,
        }
        print("LIVE_PAPER_SESSION_REPORT=" + json.dumps(report, sort_keys=True), flush=True)
        if final["open_position_count"] or not final["accounting_complete"]:
            raise RuntimeError("session ended with open positions or incomplete accounting")
        if not ledger.verify_integrity():
            raise RuntimeError("ledger integrity check failed")
        if not fills:
            raise RuntimeError("no simulated fills recorded")
    finally:
        ledger.close()
        market.close()
        temp.cleanup()

if __name__ == "__main__":
    main()
