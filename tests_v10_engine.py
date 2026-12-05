"""End-to-end tests for the v10 paper engine integration boundary."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import tempfile
import unittest

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.execution import ExecutionConfig, OrderBookSnapshot, PaperExecutionSimulator
from elite_trader_v10.paper_engine import PaperTradingEngine
from elite_trader_v10.risk import RiskConfig, RiskGovernor


class PaperTradingEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "paper-engine.sqlite3")
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        self.execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
            )
        )

    def make_ledger(self, balance="100"):
        ledger = AccountingLedger(self.path, "paper-engine-account", balance)
        self.addCleanup(ledger.close)
        return ledger

    def make_book(
        self,
        symbol="BTCUSDT",
        bids=None,
        asks=None,
        mark="100",
        captured_at=None,
    ):
        return OrderBookSnapshot(
            symbol=symbol,
            bids=tuple(bids or [("99.95", "20")]),
            asks=tuple(asks or [("100.05", "20")]),
            mark_price=mark,
            captured_at=captured_at or self.now - timedelta(milliseconds=100),
        )

    def test_engine_rejects_mismatched_ledger_and_risk_initial_balances(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(ValueError):
            PaperTradingEngine(
                ledger,
                RiskGovernor(RiskConfig(initial_balance="200")),
                self.execution,
            )

    def test_engine_sizes_executes_and_records_a_fee_aware_entry(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        book = self.make_book()
        result = engine.open_position(
            event_id="entry-event-1",
            position_id="position-1",
            book=book,
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertTrue(result.risk_decision.approved)
        self.assertLessEqual(
            result.risk_decision.total_risk_usdt,
            result.risk_decision.per_trade_budget_usdt,
        )
        self.assertEqual(result.fill.status, "FILLED")
        self.assertEqual(result.snapshot["open_position_count"], 1)
        position = result.snapshot["open_positions"][0]
        self.assertEqual(position["stop_price"], "98")
        self.assertGreater(DecimalValue(position["stop_risk_usdt"]), 0)
        self.assertIsNotNone(ledger.latest_risk_state())
        self.assertTrue(ledger.verify_integrity())

    def test_entry_retry_is_idempotent_and_does_not_duplicate_position(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="entry-idempotency-key",
            position_id="position-1",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        retry_args = dict(args)
        retry_args["market_data_fresh"] = False
        retry = engine.open_position(**retry_args)
        self.assertTrue(retry.accepted)
        self.assertEqual(retry.reason, "ALREADY_RECORDED")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)

    def test_stale_market_data_blocks_entry_before_execution(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="entry-event-1",
            position_id="position-1",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=False,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "MARKET_DATA_STALE")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)

    def test_missing_mark_for_existing_position_blocks_new_entry(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="existing-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="95",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="new-open",
            position_id="new-position",
            book=self.make_book(symbol="BTCUSDT"),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ACCOUNT_MARKS_INCOMPLETE")

    def test_open_position_without_protective_stop_blocks_new_entry(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="existing-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0.01",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="new-open",
            position_id="new-position",
            book=self.make_book(symbol="ETHUSDT"),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            mark_prices={"ETHUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertTrue(result.reason.startswith("OPEN_POSITION_RISK_UNAVAILABLE"))

    def test_mark_triggered_protective_stop_closes_position_at_book_depth(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.05",
            stop_price="98",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        exit_book = self.make_book(
            bids=[("97.95", "10")],
            asks=[("98.05", "10")],
            mark="97.5",
        )
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": exit_book},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].accepted, results[0].reason)
        final = ledger.snapshot({})
        self.assertEqual(final["open_position_count"], 0)
        self.assertEqual(final["cash"], "97.851025")
        self.assertTrue(ledger.verify_integrity())

    def test_short_protective_stop_closes_when_mark_rises_through_stop(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="short-open",
            position_id="short-position",
            symbol="ETHUSDT",
            side="SHORT",
            qty="1",
            entry_price="100",
            entry_fee="0.05",
            stop_price="102",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        exit_book = self.make_book(
            symbol="ETHUSDT",
            bids=[("102.45", "10")],
            asks=[("102.55", "10")],
            mark="102.5",
        )
        results = engine.process_protective_stops(
            mark_prices={"ETHUSDT": "102.5"},
            books_by_symbol={"ETHUSDT": exit_book},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].accepted, results[0].reason)
        final = ledger.snapshot({})
        self.assertEqual(final["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_stale_market_data_never_executes_protective_stop(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.05",
            stop_price="98",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        exit_book = self.make_book(
            bids=[("97.95", "10")],
            asks=[("98.05", "10")],
            mark="97.5",
        )
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": exit_book},
            market_data_fresh=False,
            at=self.now,
        )
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].accepted)
        self.assertEqual(results[0].reason, "MARKET_DATA_STALE")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "97.5"})["open_position_count"], 1)

    def test_triggered_protective_stop_without_book_fails_closed(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.05",
            stop_price="98",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].accepted)
        self.assertEqual(results[0].reason, "MISSING_EXIT_ORDER_BOOK")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "97.5"})["open_position_count"], 1)

    def test_protective_stop_symbol_scope_does_not_touch_other_positions(self):
        ledger = self.make_ledger("100")
        for symbol, position_id in (("BTCUSDT", "btc-position"), ("ETHUSDT", "eth-position")):
            ledger.record_position_open(
                event_id=f"open-{position_id}",
                position_id=position_id,
                symbol=symbol,
                side="LONG",
                qty="1",
                entry_price="100",
                entry_fee="0.01",
                stop_price="98",
            )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        exit_book = self.make_book(
            symbol="BTCUSDT",
            bids=[("97.95", "10")],
            asks=[("98.05", "10")],
            mark="97.5",
        )
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": exit_book},
            market_data_fresh=True,
            at=self.now,
            symbols={"BTCUSDT"},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].position_id, "btc-position")
        self.assertTrue(results[0].accepted, results[0].reason)
        remaining = ledger.snapshot({})["open_positions"]
        self.assertEqual([p["position_id"] for p in remaining], ["eth-position"])
        self.assertTrue(ledger.verify_integrity())

    def test_partial_market_exit_reduces_position_without_overclosing(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
        )
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.25",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        result = engine.close_position(
            event_id="partial-close",
            position_id="position-1",
            book=self.make_book(
                bids=[("99.95", "4")],
                asks=[("100.05", "4")],
            ),
            mark_prices={"BTCUSDT": "100"},
            quantity="2",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.fill.status, "PARTIAL")
        position = ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]
        self.assertEqual(Decimal(position["remaining_qty"]), Decimal("1"))
        self.assertTrue(ledger.verify_integrity())

    def test_close_retry_is_idempotent_after_position_is_closed(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        close_args = dict(
            event_id="close-idempotency-key",
            position_id="position-1",
            book=self.make_book(),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        first = engine.close_position(**close_args)
        self.assertTrue(first.accepted, first.reason)
        retry = engine.close_position(**close_args)
        self.assertTrue(retry.accepted)
        self.assertEqual(retry.reason, "ALREADY_RECORDED")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_close_event_id_reuse_with_different_quantity_is_rejected(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        book = self.make_book()
        first = engine.close_position(
            event_id="close-quantity-key",
            position_id="position-1",
            book=book,
            quantity="0.5",
            at=self.now,
        )
        self.assertTrue(first.accepted, first.reason)
        retry = engine.close_position(
            event_id="close-quantity-key",
            position_id="position-1",
            book=book,
            quantity="1",
            at=self.now,
        )
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_positions"][0]["remaining_qty"], "1.5")
        self.assertTrue(ledger.verify_integrity())

    def test_exit_book_must_match_position_symbol(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.close_position(
            event_id="close-wrong-book",
            position_id="position-1",
            book=self.make_book(symbol="ETHUSDT"),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ORDER_BOOK_SYMBOL_MISMATCH")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)

    def test_concurrent_entries_cannot_exceed_portfolio_stop_risk_budget(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        book = self.make_book()

        def submit(index):
            return engine.open_position(
                event_id=f"concurrent-entry-{index}",
                position_id=f"concurrent-position-{index}",
                book=book,
                side="LONG",
                stop_price="98",
                market_data_fresh=True,
                requested_notional="100",
                at=self.now,
            )

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(submit, range(20)))

        accepted = [result for result in results if result.accepted]
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        total_stop_risk = sum(
            [
                Decimal(position["stop_risk_usdt"])
                + Decimal(position["remaining_entry_fee"])
                + Decimal(position["stop_price"])
                  * Decimal(position["remaining_qty"])
                  * self.execution.config.taker_fee_rate
                for position in snapshot["open_positions"]
            ],
            Decimal("0"),
        )
        self.assertGreater(len(accepted), 0)
        self.assertLessEqual(total_stop_risk, Decimal("5"))
        self.assertEqual(snapshot["open_position_count"], len(accepted))
        self.assertTrue(ledger.verify_integrity())

    def test_emergency_risk_latch_is_restored_by_engine_restart(self):
        ledger = self.make_ledger("100")
        first = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        first.risk.update_equity(
            "85",
            at=self.now,
        )
        first._persist_risk_state_if_changed()

        restarted = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        self.assertTrue(restarted.risk.emergency_stop_latched)
        result = restarted.open_position(
            event_id="blocked-entry",
            position_id="position-1",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "EMERGENCY_STOP_LATCHED")


def DecimalValue(value):
    from decimal import Decimal
    return Decimal(str(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)
