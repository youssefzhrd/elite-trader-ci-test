"""Public Binance USD-M Futures market data and per-channel freshness tracking.

This adapter uses public market-data endpoints only. It has no order-placement methods
and accepts an injected client for deterministic tests.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import threading
import math
from typing import Any, Mapping, Optional

from .execution import OrderBookSnapshot


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _utc(value: Optional[datetime] = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _interval_seconds(interval: str) -> int:
    """Convert a Binance kline interval to seconds for candle-age validation."""
    if not isinstance(interval, str) or len(interval) < 2:
        raise ValueError("unsupported kline interval")
    unit = interval[-1]
    try:
        amount = int(interval[:-1])
    except (TypeError, ValueError) as exc:
        raise ValueError("unsupported kline interval") from exc
    factors = {"m": 60, "h": 3600, "d": 86400, "w": 604800, "M": 2592000}
    if amount <= 0 or unit not in factors:
        raise ValueError("unsupported kline interval")
    return amount * factors[unit]


class MarketDataHealth:
    DEFAULT_MAX_AGE_SECONDS = {
        "mark_price": 10.0,
        "order_book": 2.0,
        "klines": 60.0,
        "funding": 900.0,
        "open_interest": 30.0,
        "ticker_24h": 300.0,
    }
    ENTRY_REQUIRED = ("mark_price", "order_book", "klines")
    POSITION_REQUIRED = ("mark_price", "order_book")

    def __init__(self, max_age_seconds: Optional[Mapping[str, float]] = None) -> None:
        self._max_age = dict(self.DEFAULT_MAX_AGE_SECONDS)
        if max_age_seconds:
            for channel, seconds in max_age_seconds.items():
                value = float(seconds)
                if channel not in self._max_age or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"invalid freshness limit for {channel}")
                self._max_age[channel] = value
        self._states: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _key(channel: str, symbol: Optional[str]) -> tuple[str, str]:
        if channel not in MarketDataHealth.DEFAULT_MAX_AGE_SECONDS:
            raise ValueError(f"unsupported market-data channel: {channel}")
        return channel, str(symbol).upper() if symbol else "*"

    def record_success(
        self,
        channel: str,
        symbol: Optional[str] = None,
        at: Optional[datetime] = None,
        data_at: Optional[datetime] = None,
        max_age_seconds: Optional[float] = None,
    ) -> None:
        key = self._key(channel, symbol)
        now = _utc(at)
        data_timestamp = _utc(data_at) if data_at is not None else None
        freshness_limit = self._max_age[channel] if max_age_seconds is None else float(max_age_seconds)
        if not math.isfinite(freshness_limit) or freshness_limit <= 0:
            raise ValueError("max_age_seconds must be finite and positive")
        with self._lock:
            state = self._states.setdefault(
                key,
                {"last_success": None, "last_data_at": None, "freshness_limit": None,
                 "failures": 0, "consecutive_failures": 0, "last_error": None},
            )
            state["last_success"] = now
            state["last_data_at"] = data_timestamp
            state["freshness_limit"] = freshness_limit
            state["consecutive_failures"] = 0
            state["last_error"] = None

    def record_failure(
        self,
        channel: str,
        error: Any,
        symbol: Optional[str] = None,
    ) -> None:
        key = self._key(channel, symbol)
        with self._lock:
            state = self._states.setdefault(
                key,
                {"last_success": None, "failures": 0, "consecutive_failures": 0, "last_error": None},
            )
            state["failures"] += 1
            state["consecutive_failures"] += 1
            state["last_error"] = str(error)[:240]

    def is_fresh(
        self,
        channel: str,
        symbol: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        key = self._key(channel, symbol)
        with self._lock:
            # An exact-symbol state takes precedence even when its first
            # request failed and therefore has no last_success timestamp.
            # Falling back in that case could let a fresh bulk record mask a
            # symbol-specific outage and incorrectly authorize trading.
            state = self._states.get(key)
            if state is None:
                state = self._states.get((channel, "*"))
            last = (state.get("last_data_at") or state.get("last_success")) if state else None
            freshness_limit = (
                state.get("freshness_limit") if state and state.get("freshness_limit") is not None
                else self._max_age[channel]
            )
        if last is None:
            return False
        age = (_utc(now) - last).total_seconds()
        return 0 <= age <= freshness_limit

    def can_open_new_entries(self, symbol: str, now: Optional[datetime] = None) -> bool:
        return all(self.is_fresh(channel, symbol, now) for channel in self.ENTRY_REQUIRED)

    def can_manage_position(self, symbol: str, now: Optional[datetime] = None) -> bool:
        return all(self.is_fresh(channel, symbol, now) for channel in self.POSITION_REQUIRED)

    def status(self, symbol: str, now: Optional[datetime] = None) -> str:
        states = [
            self.is_fresh(channel, symbol, now)
            for channel in self.ENTRY_REQUIRED
        ]
        with self._lock:
            recent_failures = any(
                (
                    self._states.get((channel, str(symbol).upper()))
                    or self._states.get((channel, "*"))
                    or {}
                ).get("consecutive_failures", 0) > 0
                for channel in self.ENTRY_REQUIRED
            )
        if all(states) and not recent_failures:
            return "OK"
        if any(states):
            return "DEGRADED"
        return "DISCONNECTED"

    def snapshot(self, symbol: str, now: Optional[datetime] = None) -> dict[str, Any]:
        current = _utc(now)
        result: dict[str, Any] = {
            "symbol": str(symbol).upper(),
            "status": self.status(symbol, current),
            "can_open_new_entries": self.can_open_new_entries(symbol, current),
            "can_manage_position": self.can_manage_position(symbol, current),
            "channels": {},
        }
        with self._lock:
            states = {}
            for channel in self.DEFAULT_MAX_AGE_SECONDS:
                exact = self._states.get((channel, str(symbol).upper()))
                fallback = self._states.get((channel, "*"))
                selected = exact if exact is not None else fallback
                states[channel] = dict(selected or {})
        for channel, state in states.items():
            last = state.get("last_success")
            data_at = state.get("last_data_at")
            freshness_timestamp = data_at or last
            age = (current - freshness_timestamp).total_seconds() if freshness_timestamp else None
            result["channels"][channel] = {
                "last_success": last.isoformat() if last else None,
                "last_data_at": data_at.isoformat() if data_at else None,
                "age_seconds": age,
                "freshness_limit_seconds": state.get("freshness_limit", self._max_age[channel]),
                "fresh": self.is_fresh(channel, symbol, current),
                "failures": state.get("failures", 0),
                "consecutive_failures": state.get("consecutive_failures", 0),
                "last_error": state.get("last_error"),
            }
        return result


class BinanceUsdMMarketData:
    """Thin public-data adapter around python-binance's USD-M Futures client."""

    def __init__(
        self,
        client: Any = None,
        health: Optional[MarketDataHealth] = None,
    ) -> None:
        if client is None:
            try:
                from binance.client import Client
            except ImportError as exc:
                raise RuntimeError("python-binance is required for Binance market data") from exc
            client = Client(requests_params={"timeout": 10})
        self.client = client
        self.health = health or MarketDataHealth()

    def get_mark_price(self, symbol: str) -> Decimal:
        symbol = symbol.upper()
        try:
            response = self.client.futures_mark_price(symbol=symbol)
            price = _decimal(response["markPrice"], "markPrice")
            if price <= 0:
                raise ValueError("markPrice must be positive")
            data_timestamp = datetime.fromtimestamp(
                int(response["time"]) / 1000, tz=timezone.utc
            )
            self.health.record_success("mark_price", symbol, data_at=data_timestamp)
            return price
        except Exception as exc:
            self.health.record_failure("mark_price", exc, symbol)
            raise

    def get_mark_prices(self) -> dict[str, Decimal]:
        try:
            response = self.client.futures_mark_price()
            if isinstance(response, dict):
                response = [response]
            result: dict[str, Decimal] = {}
            for item in response:
                symbol = str(item["symbol"]).upper()
                price = _decimal(item["markPrice"], "markPrice")
                if price <= 0:
                    raise ValueError(f"markPrice must be positive for {symbol}")
                data_timestamp = datetime.fromtimestamp(
                    int(item["time"]) / 1000, tz=timezone.utc
                )
                result[symbol] = price
                self.health.record_success(
                    "mark_price", symbol, data_at=data_timestamp
                )
            if not result:
                raise RuntimeError("Binance returned no usable mark prices")
            return result
        except Exception as exc:
            self.health.record_failure("mark_price", exc)
            raise

    def get_order_book(
        self,
        symbol: str,
        *,
        limit: int = 20,
    ) -> OrderBookSnapshot:
        symbol = symbol.upper()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit not in (5, 10, 20, 50, 100, 500, 1000):
            raise ValueError("unsupported USD-M order-book depth limit")
        try:
            raw = self.client.futures_order_book(symbol=symbol, limit=limit)
            captured_at = datetime.now(timezone.utc)
            mark = self.get_mark_price(symbol)
            book = OrderBookSnapshot.from_raw(
                symbol,
                raw,
                mark_price=mark,
                captured_at=captured_at,
            )
            self.health.record_success("order_book", symbol, at=captured_at)
            return book
        except Exception as exc:
            self.health.record_failure("order_book", exc, symbol)
            raise

    def get_klines(
        self,
        symbol: str,
        *,
        interval: str = "5m",
        limit: int = 320,
        closed_only: bool = True,
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        symbol = symbol.upper()
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1500:
            raise ValueError("kline limit must be between 1 and 1500")
        try:
            raw = self.client.futures_klines(
                symbol=symbol, interval=interval, limit=limit
            )
            current_ms = int(_utc(now).timestamp() * 1000)
            rows: list[dict[str, Any]] = []
            previous_open_time = None
            for row in raw:
                if len(row) < 12:
                    raise ValueError("kline row is incomplete")
                open_time = int(row[0])
                close_time = int(row[6])
                if close_time < open_time:
                    raise ValueError("kline close time precedes open time")
                if previous_open_time is not None and open_time <= previous_open_time:
                    raise ValueError("kline open times must be strictly increasing")
                previous_open_time = open_time
                candle = {
                    "open_time_ms": open_time,
                    "open": _decimal(row[1], "kline open"),
                    "high": _decimal(row[2], "kline high"),
                    "low": _decimal(row[3], "kline low"),
                    "close": _decimal(row[4], "kline close"),
                    "volume": _decimal(row[5], "kline volume"),
                    "close_time_ms": close_time,
                    "quote_volume": _decimal(row[7], "kline quote volume"),
                    "trades": int(row[8]),
                    "taker_buy_base": _decimal(row[9], "taker buy base"),
                    "taker_buy_quote": _decimal(row[10], "taker buy quote"),
                }
                if (
                    candle["high"] < max(candle["open"], candle["close"], candle["low"])
                    or candle["low"] > min(candle["open"], candle["close"], candle["high"])
                    or candle["volume"] < 0
                    or candle["quote_volume"] < 0
                    or candle["trades"] < 0
                    or candle["taker_buy_base"] < 0
                    or candle["taker_buy_quote"] < 0
                    or candle["taker_buy_base"] > candle["volume"]
                    or candle["taker_buy_quote"] > candle["quote_volume"]
                ):
                    raise ValueError("kline OHLCV fields are inconsistent")
                if closed_only and close_time >= current_ms:
                    continue
                rows.append(candle)
            if not rows:
                raise RuntimeError(f"Binance returned no closed klines for {symbol}")
            interval_seconds = _interval_seconds(interval)
            latest_close_ms = max(row["close_time_ms"] for row in rows)
            latest_data_at = datetime.fromtimestamp(latest_close_ms / 1000, tz=timezone.utc)
            self.health.record_success(
                "klines",
                symbol,
                at=_utc(now),
                data_at=latest_data_at,
                max_age_seconds=interval_seconds + 60.0,
            )
            return rows
        except Exception as exc:
            self.health.record_failure("klines", exc, symbol)
            raise

    def get_funding_rate(self, symbol: str) -> dict[str, Any]:
        symbol = symbol.upper()
        try:
            response = self.client.futures_funding_rate(symbol=symbol, limit=1)
            item = response[-1] if isinstance(response, list) else response
            result = {
                "symbol": symbol,
                "funding_rate": _decimal(item["fundingRate"], "fundingRate"),
                "funding_time_ms": int(item["fundingTime"]),
            }
            self.health.record_success("funding", symbol)
            return result
        except Exception as exc:
            self.health.record_failure("funding", exc, symbol)
            raise

    def get_open_interest(self, symbol: str) -> dict[str, Any]:
        symbol = symbol.upper()
        try:
            response = self.client.futures_open_interest(symbol=symbol)
            result = {
                "symbol": symbol,
                "open_interest": _decimal(response["openInterest"], "openInterest"),
                "time_ms": int(response.get("time", 0)),
            }
            self.health.record_success("open_interest", symbol)
            return result
        except Exception as exc:
            self.health.record_failure("open_interest", exc, symbol)
            raise

    def get_24h_ticker(self, symbol: Optional[str] = None) -> Any:
        normalized = symbol.upper() if symbol else None
        try:
            response = self.client.futures_ticker(symbol=normalized) if normalized else self.client.futures_ticker()
            if normalized:
                self.health.record_success("ticker_24h", normalized)
            elif isinstance(response, list):
                for item in response:
                    item_symbol = item.get("symbol")
                    if item_symbol:
                        self.health.record_success("ticker_24h", str(item_symbol))
                if not response:
                    raise RuntimeError("Binance returned no 24h ticker data")
            else:
                self.health.record_success("ticker_24h", "*")
            return response
        except Exception as exc:
            self.health.record_failure("ticker_24h", exc, normalized)
            raise

    def close(self) -> None:
        close = getattr(self.client, "close_connection", None)
        if callable(close):
            close()
