"""Restart-aware paper engine wiring risk, execution, and accounting together.

This engine accepts externally acquired market snapshots. It has no exchange client
and cannot submit real orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional
import threading
import uuid

from .accounting import AccountingLedger, LedgerValidationError
from .execution import OrderBookSnapshot, PaperExecutionSimulator, PaperFill
from .risk import OpenPositionRisk, RiskDecision, RiskGovernor, RiskStatus


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _fmt(value: Decimal) -> str:
    normalized = value.normalize()
    return format(normalized, "f")


def _engine_serialized(method):
    """Serialize state-changing engine operations around shared ledger/risk snapshots."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._operation_lock:
            return method(self, *args, **kwargs)
    return wrapped


@dataclass(frozen=True)
class PaperEngineResult:
    accepted: bool
    reason: str
    position_id: Optional[str] = None
    risk_decision: Optional[RiskDecision] = None
    fill: Optional[PaperFill] = None
    snapshot: Optional[dict[str, Any]] = None


class PaperTradingEngine:
    """Coordinates fail-closed entry sizing, simulated fills, and ledger events."""

    def __init__(
        self,
        ledger: AccountingLedger,
        risk_governor: Optional[RiskGovernor] = None,
        execution: Optional[PaperExecutionSimulator] = None,
    ) -> None:
        self._operation_lock = threading.RLock()
        self.ledger = ledger
        self.risk = risk_governor or RiskGovernor()
        self.execution = execution or PaperExecutionSimulator()
        ledger_initial = _decimal(
            self.ledger.snapshot({})["initial_balance"], "ledger initial balance"
        )
        if self.risk.config.initial_balance != ledger_initial:
            raise ValueError("risk config initial_balance must match the accounting ledger")
        persisted = self.ledger.latest_risk_state()
        if persisted is not None:
            self.risk.restore_state(persisted)
            self._last_persisted_risk = self._durable_risk_fields(persisted)
        else:
            self._last_persisted_risk = None

    @staticmethod
    def _durable_risk_fields(state: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            state.get("peak_equity"),
            state.get("daily_start_equity"),
            state.get("utc_day"),
            state.get("emergency_stop_latched"),
            state.get("daily_loss_paused"),
        )

    def _persist_risk_state_if_changed(self) -> None:
        state = self.risk.state_dict()
        durable = self._durable_risk_fields(state)
        if durable == self._last_persisted_risk:
            return
        self.ledger.record_risk_state(
            event_id=f"risk-state:{uuid.uuid4().hex}",
            state=state,
        )
        self._last_persisted_risk = durable

    @staticmethod
    def _marks_with_book(
        mark_prices: Optional[Mapping[str, Any]],
        book: Optional[OrderBookSnapshot] = None,
    ) -> dict[str, Any]:
        marks = {
            str(symbol).upper(): value
            for symbol, value in (mark_prices or {}).items()
        }
        if book is not None:
            marks[book.symbol] = book.mark_price
        return marks

    @_engine_serialized
    def mark_to_market(
        self,
        mark_prices: Mapping[str, Any],
        *,
        market_data_fresh: bool,
        at=None,
    ) -> dict[str, Any]:
        if not isinstance(market_data_fresh, bool):
            raise ValueError("market_data_fresh must be a boolean")
        snapshot = self.ledger.snapshot(mark_prices)
        snapshot["market_data_fresh"] = market_data_fresh
        if not market_data_fresh or not snapshot["accounting_complete"]:
            snapshot["risk_status"] = None
            return snapshot
        status = self.risk.update_equity(snapshot["equity"], at=at)
        self._persist_risk_state_if_changed()
        snapshot["risk_status"] = {
            "current_equity": str(status.current_equity),
            "peak_equity": str(status.peak_equity),
            "daily_start_equity": str(status.daily_start_equity),
            "drawdown_pct": str(status.drawdown_pct),
            "daily_loss_pct": str(status.daily_loss_pct),
            "emergency_stop_latched": status.emergency_stop_latched,
            "daily_loss_paused": status.daily_loss_paused,
            "new_entries_allowed": status.new_entries_allowed,
            "utc_day": status.utc_day,
        }
        return snapshot

    def _open_position_risks(self, snapshot: Mapping[str, Any]) -> list[OpenPositionRisk]:
        risks: list[OpenPositionRisk] = []
        fee_rate = self.execution.config.taker_fee_rate
        for position in snapshot["open_positions"]:
            stop_price = position.get("stop_price")
            stop_risk = position.get("stop_risk_usdt")
            if stop_price is None or stop_risk is None:
                raise LedgerValidationError(
                    f"Open position {position['position_id']} has no protective stop"
                )
            qty = Decimal(str(position["remaining_qty"]))
            remaining_entry_fee = Decimal(str(position["remaining_entry_fee"]))
            estimated_exit_fee = Decimal(str(stop_price)) * qty * fee_rate
            total_risk = Decimal(str(stop_risk)) + remaining_entry_fee + estimated_exit_fee
            risks.append(OpenPositionRisk(position["symbol"], total_risk))
        return risks

    @_engine_serialized
    def open_position(
        self,
        *,
        event_id: str,
        position_id: str,
        book: OrderBookSnapshot,
        side: str,
        stop_price: Any,
        market_data_fresh: bool,
        mark_prices: Optional[Mapping[str, Any]] = None,
        requested_notional: Any | None = None,
        daily_trade_count: Optional[int] = None,
        same_symbol_open_count: Optional[int] = None,
        correlated_open_count: Optional[int] = None,
        at=None,
    ) -> PaperEngineResult:
        side = str(side).upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError("side must be LONG or SHORT")
        marks = self._marks_with_book(mark_prices, book)
        existing_event = self.ledger.get_event(event_id)
        if existing_event is not None:
            payload = existing_event["payload"]
            if (
                existing_event["event_type"] == "POSITION_OPENED"
                and payload.get("position_id") == position_id
                and payload.get("symbol") == book.symbol
                and payload.get("side") == side
                and payload.get("stop_price") == _fmt(_decimal(stop_price, "stop_price"))
            ):
                return PaperEngineResult(
                    True, "ALREADY_RECORDED", position_id=position_id,
                    snapshot=self.ledger.snapshot(marks),
                )
            return PaperEngineResult(
                False, "EVENT_ID_CONFLICT", position_id=position_id,
                snapshot=self.ledger.snapshot(marks),
            )
        if not isinstance(market_data_fresh, bool):
            raise ValueError("market_data_fresh must be a boolean")
        if not market_data_fresh:
            return PaperEngineResult(False, "MARKET_DATA_STALE", position_id=position_id)
        before = self.ledger.snapshot(marks)
        if not before["accounting_complete"]:
            return PaperEngineResult(
                False, "ACCOUNT_MARKS_INCOMPLETE", position_id=position_id, snapshot=before
            )

        self.risk.update_equity(before["equity"], at=at)
        self._persist_risk_state_if_changed()
        try:
            open_risks = self._open_position_risks(before)
        except LedgerValidationError as exc:
            return PaperEngineResult(
                False, f"OPEN_POSITION_RISK_UNAVAILABLE: {exc}",
                position_id=position_id, snapshot=before,
            )

        reference_entry = book.asks[0].price if side == "LONG" else book.bids[0].price
        fee_rate = self.execution.config.taker_fee_rate
        decision = self.risk.approve_entry(
            symbol=book.symbol,
            side=side,
            entry_price=reference_entry,
            stop_price=stop_price,
            equity=before["equity"],
            open_positions=open_risks,
            requested_notional=requested_notional,
            estimated_entry_fee_rate=fee_rate,
            estimated_exit_fee_rate=fee_rate,
            daily_trade_count=daily_trade_count,
            same_symbol_open_count=same_symbol_open_count,
            correlated_open_count=correlated_open_count,
            at=at,
        )
        self._persist_risk_state_if_changed()
        if not decision.approved:
            return PaperEngineResult(
                False, decision.reason, position_id=position_id,
                risk_decision=decision, snapshot=before,
            )

        fill_side = "BUY" if side == "LONG" else "SELL"
        fill = self.execution.simulate_market_order(
            book=book, side=fill_side, quantity=decision.quantity, now=at
        )
        if not fill.accepted or fill.filled_qty <= 0 or fill.average_price is None:
            return PaperEngineResult(
                False, fill.reason, position_id=position_id,
                risk_decision=decision, fill=fill, snapshot=before,
            )

        entry = fill.average_price
        stop = _decimal(stop_price, "stop_price")
        if side == "LONG":
            actual_stop_loss = max(Decimal("0"), entry - stop) * fill.filled_qty
        else:
            actual_stop_loss = max(Decimal("0"), stop - entry) * fill.filled_qty
        estimated_exit_fee = stop * fill.filled_qty * fee_rate
        actual_total_risk = actual_stop_loss + fill.fee_usdt + estimated_exit_fee
        tolerance = Decimal("0.00000001")
        if (
            actual_total_risk - decision.per_trade_budget_usdt > tolerance
            or actual_total_risk - decision.portfolio_remaining_risk_usdt > tolerance
        ):
            return PaperEngineResult(
                False, "ACTUAL_FILL_RISK_EXCEEDS_APPROVED_BUDGET",
                position_id=position_id, risk_decision=decision,
                fill=fill, snapshot=before,
            )

        try:
            self.ledger.record_position_open(
                event_id=event_id,
                position_id=position_id,
                symbol=book.symbol,
                side=side,
                qty=fill.filled_qty,
                entry_price=entry,
                entry_fee=fill.fee_usdt,
                stop_price=stop,
                occurred_at=at.isoformat() if at is not None else None,
            )
        except LedgerValidationError as exc:
            return PaperEngineResult(
                False, f"LEDGER_REJECTED: {exc}",
                position_id=position_id, risk_decision=decision,
                fill=fill, snapshot=before,
            )

        after = self.ledger.snapshot(marks)
        if after["accounting_complete"]:
            self.risk.update_equity(after["equity"], at=at)
            self._persist_risk_state_if_changed()
        return PaperEngineResult(
            True, fill.status, position_id=position_id,
            risk_decision=decision, fill=fill, snapshot=after,
        )

    @_engine_serialized
    def close_position(
        self,
        *,
        event_id: str,
        position_id: str,
        book: OrderBookSnapshot,
        mark_prices: Optional[Mapping[str, Any]] = None,
        quantity: Any | None = None,
        at=None,
    ) -> PaperEngineResult:
        marks = self._marks_with_book(mark_prices, book)
        existing_event = self.ledger.get_event(event_id)
        if existing_event is not None:
            payload = existing_event["payload"]
            is_close_event = existing_event["event_type"] in (
                "POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED"
            )
            same_position = payload.get("position_id") == position_id
            same_requested_quantity = (
                quantity is None
                or _fmt(_decimal(quantity, "close quantity")) == payload.get("qty")
            )
            if is_close_event and same_position and same_requested_quantity:
                return PaperEngineResult(
                    True, "ALREADY_RECORDED", position_id=position_id,
                    snapshot=self.ledger.snapshot(marks),
                )
            return PaperEngineResult(
                False, "EVENT_ID_CONFLICT", position_id=position_id,
                snapshot=self.ledger.snapshot(marks),
            )
        before = self.ledger.snapshot(marks)
        position = next(
            (p for p in before["open_positions"] if p["position_id"] == position_id),
            None,
        )
        if position is None:
            return PaperEngineResult(
                False, "POSITION_NOT_OPEN", position_id=position_id, snapshot=before
            )
        if book.symbol != position["symbol"]:
            return PaperEngineResult(
                False, "ORDER_BOOK_SYMBOL_MISMATCH",
                position_id=position_id, snapshot=before,
            )
        remaining = _decimal(position["remaining_qty"], "remaining_qty")
        requested = remaining if quantity is None else _decimal(quantity, "close quantity")
        if requested <= 0 or requested > remaining:
            return PaperEngineResult(
                False, "INVALID_CLOSE_QUANTITY", position_id=position_id, snapshot=before
            )

        fill_side = "SELL" if position["side"] == "LONG" else "BUY"
        fill = self.execution.simulate_market_order(
            book=book, side=fill_side, quantity=requested, now=at
        )
        if not fill.accepted or fill.filled_qty <= 0 or fill.average_price is None:
            return PaperEngineResult(
                False, fill.reason, position_id=position_id, fill=fill, snapshot=before
            )
        try:
            self.ledger.record_position_close(
                event_id=event_id,
                position_id=position_id,
                qty=fill.filled_qty,
                exit_price=fill.average_price,
                exit_fee=fill.fee_usdt,
                occurred_at=at.isoformat() if at is not None else None,
            )
        except LedgerValidationError as exc:
            return PaperEngineResult(
                False, f"LEDGER_REJECTED: {exc}",
                position_id=position_id, fill=fill, snapshot=before,
            )

        after = self.ledger.snapshot(marks)
        if after["accounting_complete"]:
            self.risk.update_equity(after["equity"], at=at)
            self._persist_risk_state_if_changed()
        return PaperEngineResult(
            True, fill.status, position_id=position_id, fill=fill, snapshot=after
        )

    @_engine_serialized
    def update_stop(
        self,
        *,
        event_id: str,
        position_id: str,
        new_stop_price: Any,
        reason: str,
        at=None,
    ) -> bool:
        return self.ledger.record_position_stop_update(
            event_id=event_id,
            position_id=position_id,
            new_stop_price=new_stop_price,
            reason=reason,
            occurred_at=at.isoformat() if at is not None else None,
        )

    @_engine_serialized
    def apply_funding(
        self,
        *,
        event_id: str,
        amount: Any,
        position_id: Optional[str] = None,
        mark_prices: Optional[Mapping[str, Any]] = None,
        at=None,
    ) -> bool:
        applied = self.ledger.record_funding(
            event_id=event_id,
            amount=amount,
            position_id=position_id,
            occurred_at=at.isoformat() if at is not None else None,
        )
        if applied and mark_prices is not None:
            self.mark_to_market(mark_prices, market_data_fresh=True, at=at)
        return applied

    @_engine_serialized
    def process_protective_stops(
        self,
        *,
        mark_prices: Mapping[str, Any],
        books_by_symbol: Mapping[str, OrderBookSnapshot],
        market_data_fresh: bool,
        at=None,
        symbols: Optional[set[str]] = None,
    ) -> list[PaperEngineResult]:
        if not isinstance(market_data_fresh, bool):
            raise ValueError("market_data_fresh must be a boolean")
        if not market_data_fresh:
            return [PaperEngineResult(False, "MARKET_DATA_STALE")]
        selected_symbols = (
            {str(symbol).upper() for symbol in symbols} if symbols is not None else None
        )
        marks = self._marks_with_book(mark_prices)
        books = {str(symbol).upper(): book for symbol, book in books_by_symbol.items()}
        self.mark_to_market(marks, market_data_fresh=True, at=at)
        snapshot = self.ledger.snapshot(marks)
        results: list[PaperEngineResult] = []
        for position in snapshot["open_positions"]:
            symbol = position["symbol"]
            if selected_symbols is not None and symbol not in selected_symbols:
                continue
            stop_raw = position.get("stop_price")
            mark_raw = marks.get(symbol)
            if stop_raw is None:
                results.append(PaperEngineResult(
                    False, "MISSING_PROTECTIVE_STOP", position_id=position["position_id"]
                ))
                continue
            if mark_raw is None:
                results.append(PaperEngineResult(
                    False, "MISSING_MARK_PRICE", position_id=position["position_id"]
                ))
                continue
            stop = _decimal(stop_raw, "stop_price")
            mark = _decimal(mark_raw, "mark_price")
            triggered = (
                (position["side"] == "LONG" and mark <= stop)
                or (position["side"] == "SHORT" and mark >= stop)
            )
            if not triggered:
                continue
            book = books.get(symbol)
            if book is None:
                results.append(PaperEngineResult(
                    False, "MISSING_EXIT_ORDER_BOOK", position_id=position["position_id"]
                ))
                continue
            if book.symbol != symbol:
                results.append(PaperEngineResult(
                    False, "ORDER_BOOK_SYMBOL_MISMATCH", position_id=position["position_id"]
                ))
                continue
            results.append(
                self.close_position(
                    event_id=f"protective-stop:{uuid.uuid4().hex}",
                    position_id=position["position_id"],
                    book=book,
                    mark_prices=mark_prices,
                    quantity=position["remaining_qty"],
                    at=at,
                )
            )
        return results
