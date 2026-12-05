"""Tests for public USD-M market-data parsing and freshness controls."""
from datetime import datetime, timedelta, timezone
import unittest

from elite_trader_v10.market_data import BinanceUsdMMarketData, MarketDataHealth


class FakeBinanceClient:
    def __init__(self, now_ms):
        self.now_ms = now_ms
        self.fail_mark = False

    def futures_mark_price(self, symbol=None):
        if self.fail_mark:
            raise RuntimeError("simulated mark-price outage")
        if symbol:
            return {"symbol": symbol, "markPrice": "100.25", "time": self.now_ms}
        return [
            {"symbol": "BTCUSDT", "markPrice": "100.25", "time": self.now_ms},
            {"symbol": "ETHUSDT", "markPrice": "50.5", "time": self.now_ms},
        ]

    def futures_order_book(self, symbol, limit):
        return {
            "lastUpdateId": 123,
            "bids": [["100.20", "5"], ["100.15", "10"]],
            "asks": [["100.30", "6"], ["100.35", "8"]],
        }

    def futures_klines(self, symbol, interval, limit):
        closed = [
            self.now_ms - 300000,
            "100", "101", "99", "100.5", "10",
            self.now_ms - 1,
            "1000", 20, "5", "500", "0",
        ]
        open_candle = [
            self.now_ms,
            "100.5", "102", "100", "101", "12",
            self.now_ms + 299999,
            "1200", 22, "6", "600", "0",
        ]
        return [closed, open_candle]

    def futures_funding_rate(self, symbol, limit):
        return [{
            "symbol": symbol,
            "fundingRate": "0.0001",
            "fundingTime": self.now_ms,
        }]

    def futures_open_interest(self, symbol):
        return {"symbol": symbol, "openInterest": "1234.5", "time": self.now_ms}

    def futures_ticker(self, symbol=None):
        if symbol:
            return {"symbol": symbol, "priceChangePercent": "1.2"}
        return [
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2"},
            {"symbol": "ETHUSDT", "priceChangePercent": "-0.5"},
        ]


class MarketDataHealthTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    def test_entry_and_position_freshness_are_channel_specific(self):
        health = MarketDataHealth({
            "mark_price": 2,
            "order_book": 2,
            "klines": 60,
        })
        for channel in ("mark_price", "order_book", "klines"):
            health.record_success(channel, "BTCUSDT", self.now)
        self.assertTrue(health.can_open_new_entries("BTCUSDT", self.now + timedelta(seconds=1)))
        self.assertTrue(health.can_manage_position("BTCUSDT", self.now + timedelta(seconds=1)))
        self.assertEqual(health.status("BTCUSDT", self.now + timedelta(seconds=1)), "OK")
        self.assertFalse(health.can_open_new_entries("BTCUSDT", self.now + timedelta(seconds=3)))
        self.assertFalse(health.can_manage_position("BTCUSDT", self.now + timedelta(seconds=3)))
        self.assertEqual(health.status("BTCUSDT", self.now + timedelta(seconds=3)), "DEGRADED")
        self.assertEqual(health.status("BTCUSDT", self.now + timedelta(seconds=100)), "DISCONNECTED")

    def test_failures_are_visible_and_success_resets_consecutive_count(self):
        health = MarketDataHealth()
        health.record_success("mark_price", "BTCUSDT", self.now)
        health.record_failure("mark_price", "temporary timeout", "BTCUSDT")
        state = health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertEqual(state["last_error"], "temporary timeout")
        self.assertTrue(state["fresh"])
        for channel in ("order_book", "klines"):
            health.record_success(channel, "BTCUSDT", self.now)
        self.assertEqual(health.status("BTCUSDT", self.now), "DEGRADED")
        self.assertTrue(health.can_open_new_entries("BTCUSDT", self.now))
        health.record_success("mark_price", "BTCUSDT", self.now + timedelta(seconds=1))
        state = health.snapshot("BTCUSDT", self.now + timedelta(seconds=1))["channels"]["mark_price"]
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertIsNone(state["last_error"])

    def test_exact_symbol_failure_is_not_masked_by_fresh_bulk_state(self):
        health = MarketDataHealth()
        health.record_success("mark_price", at=self.now)
        health.record_failure("mark_price", "symbol-specific timeout", "BTCUSDT")
        self.assertFalse(health.is_fresh("mark_price", "BTCUSDT", self.now))
        self.assertTrue(health.is_fresh("mark_price", "ETHUSDT", self.now))
        state = health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["last_error"], "symbol-specific timeout")
        self.assertEqual(state["consecutive_failures"], 1)

    def test_bulk_health_success_falls_back_when_symbol_state_is_absent(self):
        health = MarketDataHealth()
        health.record_success("mark_price", at=self.now)
        self.assertTrue(health.is_fresh("mark_price", "BTCUSDT", self.now))

    def test_invalid_freshness_limits_are_rejected(self):
        with self.assertRaises(ValueError):
            MarketDataHealth({"mark_price": 0})
        with self.assertRaises(ValueError):
            MarketDataHealth({"mark_price": float("nan")})


class BinanceUsdMMarketDataTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        self.client = FakeBinanceClient(int(self.now.timestamp() * 1000))
        self.health = MarketDataHealth()
        self.adapter = BinanceUsdMMarketData(self.client, self.health)

    def test_mark_price_uses_mark_price_field_and_bulk_maps_symbols(self):
        self.assertEqual(str(self.adapter.get_mark_price("btcusdt")), "100.25")
        bulk = self.adapter.get_mark_prices()
        self.assertEqual(str(bulk["BTCUSDT"]), "100.25")
        self.assertEqual(str(bulk["ETHUSDT"]), "50.5")
        self.assertTrue(self.health.is_fresh("mark_price", "BTCUSDT", self.now))

    def test_mark_price_freshness_uses_exchange_data_timestamp(self):
        old_ms = int((self.now - timedelta(seconds=30)).timestamp() * 1000)
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "100.25", "time": old_ms
        }
        self.adapter.get_mark_price("BTCUSDT")
        self.assertFalse(self.health.is_fresh("mark_price", "BTCUSDT", self.now))

    def test_mark_price_requires_exchange_timestamp(self):
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "100.25"
        }
        with self.assertRaises(KeyError):
            self.adapter.get_mark_price("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertFalse(state["fresh"])

    def test_order_book_combines_visible_depth_with_mark_price(self):
        self.client.now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        book = self.adapter.get_order_book("btcusdt", limit=20)
        self.assertEqual(book.symbol, "BTCUSDT")
        self.assertEqual(str(book.mark_price), "100.25")
        self.assertEqual(str(book.bids[0].price), "100.20")
        self.assertEqual(str(book.asks[0].price), "100.30")
        state = self.health.snapshot("BTCUSDT")["channels"]["order_book"]
        self.assertEqual(
            datetime.fromisoformat(state["last_success"]), book.captured_at
        )
        self.assertTrue(self.health.can_manage_position("BTCUSDT", datetime.now(timezone.utc)))

    def test_klines_exclude_the_current_unclosed_candle(self):
        rows = self.adapter.get_klines(
            "BTCUSDT", interval="5m", limit=2, now=self.now
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0]["close"]), "100.5")
        self.assertTrue(self.health.is_fresh("klines", "BTCUSDT", self.now))

    def test_inconsistent_ohlcv_candle_is_rejected_and_recorded(self):
        now_ms = int(self.now.timestamp() * 1000)
        malformed = [
            now_ms - 300000,
            "100", "99", "98", "100.5", "10",
            now_ms - 1, "1000", 20, "5", "500", "0",
        ]
        self.client.futures_klines = lambda symbol, interval, limit: [malformed]
        with self.assertRaisesRegex(ValueError, "OHLCV fields are inconsistent"):
            self.adapter.get_klines(
                "BTCUSDT", interval="5m", limit=1, now=self.now
            )
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["klines"]
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertIn("inconsistent", state["last_error"])

    def test_non_monotonic_kline_timestamps_are_rejected(self):
        now_ms = int(self.now.timestamp() * 1000)
        valid = [
            now_ms - 300000, "100", "101", "99", "100.5", "10",
            now_ms - 1, "1000", 20, "5", "500", "0",
        ]
        duplicate = list(valid)
        self.client.futures_klines = lambda symbol, interval, limit: [valid, duplicate]
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            self.adapter.get_klines(
                "BTCUSDT", interval="5m", limit=2, now=self.now
            )

    def test_old_closed_candles_are_stale_after_successful_request(self):
        now_ms = int(self.now.timestamp() * 1000)
        stale_row = [
            now_ms - 1500000,
            "100", "101", "99", "100", "1",
            now_ms - 1200000,
            "100", 1, "1", "100", "0",
        ]
        self.client.futures_klines = lambda symbol, interval, limit: [stale_row]
        rows = self.adapter.get_klines(
            "BTCUSDT", interval="5m", limit=1, now=self.now
        )
        self.assertEqual(len(rows), 1)
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["klines"]
        self.assertIsNotNone(state["last_success"])
        self.assertIsNotNone(state["last_data_at"])
        self.assertGreater(state["age_seconds"], 1000)
        self.assertFalse(state["fresh"])
        self.assertFalse(self.health.can_open_new_entries("BTCUSDT", self.now))

    def test_funding_and_open_interest_are_parsed_as_decimals(self):
        funding = self.adapter.get_funding_rate("BTCUSDT")
        oi = self.adapter.get_open_interest("BTCUSDT")
        self.assertEqual(str(funding["funding_rate"]), "0.0001")
        self.assertEqual(str(oi["open_interest"]), "1234.5")
        self.assertTrue(self.health.is_fresh("funding", "BTCUSDT"))
        self.assertTrue(self.health.is_fresh("open_interest", "BTCUSDT"))

    def test_bulk_ticker_updates_each_symbol_health(self):
        self.adapter.get_24h_ticker()
        self.assertTrue(self.health.is_fresh("ticker_24h", "BTCUSDT"))
        self.assertTrue(self.health.is_fresh("ticker_24h", "ETHUSDT"))

    def test_market_data_failure_is_recorded_and_propagated(self):
        self.client.fail_mark = True
        with self.assertRaises(RuntimeError):
            self.adapter.get_mark_price("BTCUSDT")
        state = self.health.snapshot("BTCUSDT")["channels"]["mark_price"]
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertIn("outage", state["last_error"])

    def test_unsupported_order_book_depth_is_rejected(self):
        with self.assertRaises(ValueError):
            self.adapter.get_order_book("BTCUSDT", limit=17)


if __name__ == "__main__":
    unittest.main(verbosity=2)
