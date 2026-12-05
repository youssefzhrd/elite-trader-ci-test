"""Tests for the v10 paper-only order-book execution simulator."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from elite_trader_v10.execution import (
    BookLevel,
    ExecutionConfig,
    OrderBookSnapshot,
    PaperExecutionSimulator,
)


class PaperExecutionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    def make_book(self, bids=None, asks=None, captured_at=None):
        return OrderBookSnapshot(
            symbol="BTCUSDT",
            bids=tuple(bids or [("99.95", "20")]),
            asks=tuple(asks or [("100.05", "20")]),
            mark_price="100",
            captured_at=captured_at or self.now - timedelta(milliseconds=100),
        )

    def test_buy_walks_ask_depth_and_calculates_fee_and_slippage(self):
        config = ExecutionConfig(
            taker_fee_rate="0.001",
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=50,
            depth_participation_rate="1",
        )
        book = self.make_book(
            bids=[("99.95", "20")],
            asks=[("100.05", "5"), ("100.10", "10")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="12", now=self.now
        )
        self.assertTrue(fill.accepted)
        self.assertEqual(fill.status, "FILLED")
        self.assertEqual(fill.filled_qty, Decimal("12"))
        self.assertEqual(fill.unfilled_qty, Decimal("0"))
        self.assertEqual(fill.notional_usdt, Decimal("1200.95"))
        self.assertEqual(fill.fee_usdt, Decimal("1.20095"))
        self.assertEqual(len(fill.fills), 2)
        self.assertGreater(fill.slippage_bps, Decimal("0"))

    def test_sell_walks_bid_depth(self):
        config = ExecutionConfig(
            taker_fee_rate="0.001",
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="1",
        )
        book = self.make_book(
            bids=[("99.95", "5"), ("99.90", "10")],
            asks=[("100.05", "20")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="SELL", quantity="8", now=self.now
        )
        self.assertTrue(fill.accepted)
        self.assertEqual(fill.status, "FILLED")
        self.assertEqual(fill.notional_usdt, Decimal("799.45"))
        self.assertEqual(fill.fee_usdt, Decimal("0.79945"))
        self.assertEqual(fill.slippage_bps, Decimal("6.875"))

    def test_insufficient_visible_depth_returns_partial_fill(self):
        config = ExecutionConfig(
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="0.25",
        )
        book = self.make_book(
            bids=[("99.95", "4")],
            asks=[("100.05", "4")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="2", now=self.now
        )
        self.assertTrue(fill.accepted)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.filled_qty, Decimal("1.00"))
        self.assertEqual(fill.unfilled_qty, Decimal("1.00"))

    def test_stale_book_is_rejected(self):
        config = ExecutionConfig(max_book_age_ms=1000, assumed_latency_ms=0)
        book = self.make_book(captured_at=self.now - timedelta(seconds=2))
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "STALE_ORDER_BOOK")
        self.assertEqual(fill.filled_qty, Decimal("0"))

    def test_wide_spread_is_rejected(self):
        config = ExecutionConfig(max_spread_bps="50", assumed_latency_ms=0)
        book = self.make_book(
            bids=[("99", "10")],
            asks=[("101", "10")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "SPREAD_TOO_WIDE")

    def test_excessive_depth_slippage_is_rejected(self):
        config = ExecutionConfig(
            max_spread_bps="20",
            max_slippage_bps="20",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="1",
        )
        book = self.make_book(
            bids=[("99.95", "20")],
            asks=[("100.05", "1"), ("101", "20")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="10", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "SLIPPAGE_LIMIT_EXCEEDED")
        self.assertEqual(fill.filled_qty, Decimal("0"))

    def test_future_dated_book_is_rejected(self):
        book = self.make_book(captured_at=self.now + timedelta(seconds=1))
        fill = PaperExecutionSimulator().simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "BOOK_TIMESTAMP_IN_FUTURE")

    def test_book_levels_must_be_sorted_and_non_crossed(self):
        with self.assertRaises(ValueError):
            self.make_book(
                bids=[("99", "1"), ("99.5", "1")],
                asks=[("100", "1")],
            )
        with self.assertRaises(ValueError):
            self.make_book(
                bids=[("100", "1")],
                asks=[("99.9", "1")],
            )

    def test_raw_exchange_book_can_be_normalized(self):
        book = OrderBookSnapshot.from_raw(
            "BTCUSDT",
            {"bids": [["99.95", "10"]], "asks": [["100.05", "12"]]},
            mark_price="100",
            captured_at=self.now,
        )
        self.assertEqual(book.symbol, "BTCUSDT")
        self.assertEqual(book.bids[0], BookLevel(Decimal("99.95"), Decimal("10")))
        self.assertEqual(book.asks[0].quantity, Decimal("12"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
