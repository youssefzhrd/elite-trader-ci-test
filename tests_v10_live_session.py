"""Tests for freshness-gated paper position closing."""
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock

from live_market_paper_session import close_position_if_fresh


class ClosePositionFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        self.market = Mock()
        self.engine = Mock()
        self.book = object()

    def test_stale_mark_or_order_book_blocks_close(self):
        self.market.health.can_manage_position.return_value = False
        result = close_position_if_fresh(
            market=self.market, engine=self.engine, symbol="BTCUSDT",
            position_id="p1", book=self.book, mark_prices={"BTCUSDT": "100"},
            event_id="close-1", at=self.now,
        )
        self.assertIsNone(result)
        self.engine.close_position.assert_not_called()
        self.market.health.can_manage_position.assert_called_once_with("BTCUSDT", self.now)

    def test_fresh_channels_allow_paper_close(self):
        expected = object()
        self.market.health.can_manage_position.return_value = True
        self.engine.close_position.return_value = expected
        result = close_position_if_fresh(
            market=self.market, engine=self.engine, symbol="ETHUSDT",
            position_id="p2", book=self.book, mark_prices={"ETHUSDT": "100"},
            event_id="close-2", at=self.now,
        )
        self.assertIs(result, expected)
        self.engine.close_position.assert_called_once_with(
            event_id="close-2", position_id="p2", book=self.book,
            mark_prices={"ETHUSDT": "100"}, at=self.now,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
