"""Deterministic paper-only execution simulation using visible order-book depth."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional


def _d(value: Any, field: str) -> Decimal:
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


@dataclass(frozen=True)
class BookLevel:
    price: Decimal
    quantity: Decimal

    def __post_init__(self) -> None:
        price = _d(self.price, "book level price")
        quantity = _d(self.quantity, "book level quantity")
        if price <= 0 or quantity <= 0:
            raise ValueError("book level price and quantity must be positive")
        object.__setattr__(self, "price", price)
        object.__setattr__(self, "quantity", quantity)


@dataclass(frozen=True)
class OrderBookSnapshot:
    symbol: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    mark_price: Decimal
    captured_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("order-book symbol must be non-empty")
        bids = tuple(
            level if isinstance(level, BookLevel) else BookLevel(*level)
            for level in self.bids
        )
        asks = tuple(
            level if isinstance(level, BookLevel) else BookLevel(*level)
            for level in self.asks
        )
        if not bids or not asks:
            raise ValueError("both bid and ask depth are required")
        if any(bids[i].price < bids[i + 1].price for i in range(len(bids) - 1)):
            raise ValueError("bids must be sorted from highest to lowest")
        if any(asks[i].price > asks[i + 1].price for i in range(len(asks) - 1)):
            raise ValueError("asks must be sorted from lowest to highest")
        if bids[0].price >= asks[0].price:
            raise ValueError("best bid must be below best ask")
        mark = _d(self.mark_price, "mark_price")
        if mark <= 0:
            raise ValueError("mark_price must be positive")
        object.__setattr__(self, "symbol", self.symbol.strip().upper())
        object.__setattr__(self, "bids", bids)
        object.__setattr__(self, "asks", asks)
        object.__setattr__(self, "mark_price", mark)
        object.__setattr__(self, "captured_at", _utc(self.captured_at))

    @classmethod
    def from_raw(
        cls,
        symbol: str,
        payload: Mapping[str, Any],
        mark_price: Any,
        captured_at: Optional[datetime] = None,
    ) -> "OrderBookSnapshot":
        return cls(
            symbol=symbol,
            bids=tuple(BookLevel(level[0], level[1]) for level in payload.get("bids", [])),
            asks=tuple(BookLevel(level[0], level[1]) for level in payload.get("asks", [])),
            mark_price=_d(mark_price, "mark_price"),
            captured_at=_utc(captured_at),
        )


@dataclass(frozen=True)
class ExecutionConfig:
    taker_fee_rate: Decimal = Decimal("0.0005")
    max_spread_bps: Decimal = Decimal("25")
    max_slippage_bps: Decimal = Decimal("50")
    max_book_age_ms: int = 2000
    assumed_latency_ms: int = 150
    depth_participation_rate: Decimal = Decimal("0.25")

    def __post_init__(self) -> None:
        for field in (
            "taker_fee_rate",
            "max_spread_bps",
            "max_slippage_bps",
            "depth_participation_rate",
        ):
            object.__setattr__(self, field, _d(getattr(self, field), field))
        if self.taker_fee_rate < 0 or self.taker_fee_rate > Decimal("0.01"):
            raise ValueError("taker_fee_rate must be between 0 and 1%")
        if self.max_spread_bps <= 0 or self.max_slippage_bps <= 0:
            raise ValueError("spread and slippage limits must be positive")
        if (isinstance(self.max_book_age_ms, bool)
                or not isinstance(self.max_book_age_ms, int)
                or self.max_book_age_ms <= 0):
            raise ValueError("max_book_age_ms must be a positive integer")
        if (isinstance(self.assumed_latency_ms, bool)
                or not isinstance(self.assumed_latency_ms, int)
                or self.assumed_latency_ms < 0):
            raise ValueError("assumed_latency_ms must be a non-negative integer")
        if not (Decimal("0") < self.depth_participation_rate <= Decimal("1")):
            raise ValueError("depth_participation_rate must be in (0, 1]")


@dataclass(frozen=True)
class FillSlice:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class PaperFill:
    accepted: bool
    status: str
    reason: str
    symbol: str
    side: str
    requested_qty: Decimal
    filled_qty: Decimal
    unfilled_qty: Decimal
    average_price: Optional[Decimal]
    notional_usdt: Decimal
    fee_usdt: Decimal
    reference_mid: Decimal
    spread_bps: Decimal
    slippage_bps: Optional[Decimal]
    effective_book_age_ms: int
    fills: tuple[FillSlice, ...]


class PaperExecutionSimulator:
    """Simulate marketable orders against a captured book; contains no exchange client."""

    def __init__(self, config: Optional[ExecutionConfig] = None) -> None:
        self.config = config or ExecutionConfig()

    @staticmethod
    def _rejected(
        book: OrderBookSnapshot,
        side: str,
        quantity: Decimal,
        reason: str,
        mid: Decimal,
        spread_bps: Decimal,
        age_ms: int,
    ) -> PaperFill:
        return PaperFill(
            accepted=False,
            status="REJECTED",
            reason=reason,
            symbol=book.symbol,
            side=side,
            requested_qty=quantity,
            filled_qty=Decimal("0"),
            unfilled_qty=quantity,
            average_price=None,
            notional_usdt=Decimal("0"),
            fee_usdt=Decimal("0"),
            reference_mid=mid,
            spread_bps=spread_bps,
            slippage_bps=None,
            effective_book_age_ms=age_ms,
            fills=(),
        )

    def simulate_market_order(
        self,
        *,
        book: OrderBookSnapshot,
        side: str,
        quantity: Any,
        now: Optional[datetime] = None,
    ) -> PaperFill:
        side = str(side).upper()
        if side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        requested = _d(quantity, "quantity")
        if requested <= 0:
            raise ValueError("quantity must be positive")

        current = _utc(now)
        age = (current - book.captured_at).total_seconds()
        if age < 0:
            return self._rejected(
                book, side, requested, "BOOK_TIMESTAMP_IN_FUTURE",
                (book.bids[0].price + book.asks[0].price) / 2,
                Decimal("0"), 0,
            )
        age_ms = int(age * 1000) + self.config.assumed_latency_ms
        best_bid = book.bids[0].price
        best_ask = book.asks[0].price
        mid = (best_bid + best_ask) / 2
        spread_bps = (best_ask - best_bid) / mid * Decimal("10000")

        if age_ms > self.config.max_book_age_ms:
            return self._rejected(
                book, side, requested, "STALE_ORDER_BOOK", mid, spread_bps, age_ms
            )
        if spread_bps > self.config.max_spread_bps:
            return self._rejected(
                book, side, requested, "SPREAD_TOO_WIDE", mid, spread_bps, age_ms
            )

        levels = book.asks if side == "BUY" else book.bids
        remaining = requested
        filled = Decimal("0")
        notional = Decimal("0")
        slices: list[FillSlice] = []

        for level in levels:
            available = level.quantity * self.config.depth_participation_rate
            take = min(remaining, available)
            if take <= 0:
                continue
            slices.append(FillSlice(level.price, take))
            filled += take
            notional += level.price * take
            remaining -= take
            if remaining == 0:
                break

        if filled == 0:
            return self._rejected(
                book, side, requested, "NO_EXECUTABLE_DEPTH", mid, spread_bps, age_ms
            )

        average = notional / filled
        if side == "BUY":
            slippage_bps = (average - mid) / mid * Decimal("10000")
        else:
            slippage_bps = (mid - average) / mid * Decimal("10000")

        if slippage_bps > self.config.max_slippage_bps:
            return self._rejected(
                book, side, requested, "SLIPPAGE_LIMIT_EXCEEDED", mid, spread_bps, age_ms
            )

        fee = notional * self.config.taker_fee_rate
        complete = remaining == 0
        return PaperFill(
            accepted=True,
            status="FILLED" if complete else "PARTIAL",
            reason="FILLED" if complete else "INSUFFICIENT_VISIBLE_DEPTH",
            symbol=book.symbol,
            side=side,
            requested_qty=requested,
            filled_qty=filled,
            unfilled_qty=remaining,
            average_price=average,
            notional_usdt=notional,
            fee_usdt=fee,
            reference_mid=mid,
            spread_bps=spread_bps,
            slippage_bps=slippage_bps,
            effective_book_age_ms=age_ms,
            fills=tuple(slices),
        )
