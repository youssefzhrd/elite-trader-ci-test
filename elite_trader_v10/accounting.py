"""Append-only, hash-chained paper-accounting ledger for Elite Trader v10.

Money is represented with Decimal values. Events are immutable; mutable SQL tables
are projections that are checked against the event stream during integrity audits.
This module is deliberately independent of the v9.1 portfolio implementation.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Optional


_ZERO_HASH = "0" * 64
_SCHEMA_VERSION = "2"


class LedgerError(RuntimeError):
    """Base exception for accounting-ledger failures."""


class LedgerIntegrityError(LedgerError):
    """Raised when the event chain or a materialized projection is inconsistent."""


class LedgerValidationError(LedgerError):
    """Raised when an event would create invalid accounting state."""


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LedgerValidationError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise LedgerValidationError(f"{field} must be finite")
    return result


def _fmt(value: Decimal) -> str:
    return format(value, "f")


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _utc_iso(value: Optional[str] = None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if not isinstance(value, str) or not value.strip():
        raise LedgerValidationError("occurred_at must be a non-empty timestamp string")
    return value


class AccountingLedger:
    """A single-account append-only ledger with idempotent events and replay checks.

    The ledger records paper-account cash flows and position lifecycle events.
    It never submits exchange orders and uses no exchange credentials.
    """

    def __init__(
        self,
        db_path: str | Path,
        account_id: str,
        initial_balance: Any | None = None,
    ) -> None:
        if not isinstance(account_id, str) or not account_id.strip():
            raise LedgerValidationError("account_id must be a non-empty string")
        self.account_id = account_id.strip()
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 10000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = FULL")
        try:
            self._create_schema()
            self._ensure_account(initial_balance)
            self.verify_integrity()
        except Exception:
            self._conn.close()
            raise

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ledger_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS account_state (
                    account_id TEXT PRIMARY KEY,
                    initial_balance TEXT NOT NULL,
                    cash TEXT NOT NULL,
                    realized_net_pnl TEXT NOT NULL,
                    total_fees TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    stop_price TEXT,
                    stop_reason TEXT,
                    entry_price TEXT NOT NULL,
                    original_qty TEXT NOT NULL,
                    remaining_qty TEXT NOT NULL,
                    entry_fee_total TEXT NOT NULL,
                    remaining_entry_fee TEXT NOT NULL,
                    realized_gross_pnl TEXT NOT NULL,
                    exit_fees TEXT NOT NULL,
                    funding_total TEXT NOT NULL,
                    status TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT
                );

                CREATE TRIGGER IF NOT EXISTS ledger_events_no_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END;

                CREATE TRIGGER IF NOT EXISTS ledger_events_no_delete
                BEFORE DELETE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END;
                """
            )

    def _meta(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _ensure_account(self, initial_balance: Any | None) -> None:
        with self._lock:
            stored_account = self._meta("account_id")
            if stored_account is None:
                existing_events = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM ledger_events"
                ).fetchone()["n"]
                if existing_events:
                    raise LedgerIntegrityError("Events exist but account metadata is missing")
                if initial_balance is None:
                    raise LedgerValidationError(
                        "initial_balance is required when creating a new ledger"
                    )
                balance = _decimal(initial_balance, "initial_balance")
                if balance <= 0:
                    raise LedgerValidationError("initial_balance must be positive")
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._set_meta("account_id", self.account_id)
                    self._set_meta("initial_balance", _fmt(balance))
                    self._set_meta("schema_version", _SCHEMA_VERSION)
                    self._conn.execute(
                        "INSERT INTO account_state VALUES(?, ?, ?, ?, ?)",
                        (
                            self.account_id,
                            _fmt(balance),
                            _fmt(balance),
                            _fmt(Decimal("0")),
                            _fmt(Decimal("0")),
                        ),
                    )
                    self._insert_event_locked(
                        event_id=f"account-init:{self.account_id}",
                        event_type="ACCOUNT_INITIALIZED",
                        payload={"initial_balance": _fmt(balance)},
                        occurred_at=None,
                    )
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
                return

            if stored_account != self.account_id:
                raise LedgerIntegrityError(
                    f"Ledger belongs to account {stored_account!r}, not {self.account_id!r}"
                )
            stored_version = self._meta("schema_version")
            if stored_version == "1":
                columns = {
                    str(row["name"])
                    for row in self._conn.execute("PRAGMA table_info(positions)").fetchall()
                }
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if "stop_price" not in columns:
                        self._conn.execute("ALTER TABLE positions ADD COLUMN stop_price TEXT")
                    if "stop_reason" not in columns:
                        self._conn.execute("ALTER TABLE positions ADD COLUMN stop_reason TEXT")
                    self._set_meta("schema_version", _SCHEMA_VERSION)
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
            elif stored_version != _SCHEMA_VERSION:
                raise LedgerIntegrityError("Unsupported accounting-ledger schema version")
            stored_balance = _decimal(self._meta("initial_balance"), "stored initial_balance")
            if initial_balance is not None:
                requested = _decimal(initial_balance, "initial_balance")
                if requested != stored_balance:
                    raise LedgerValidationError(
                        "Configured initial balance differs from the existing ledger; "
                        "use an explicit migration, never silently reset the account"
                    )
            state = self._conn.execute(
                "SELECT account_id FROM account_state WHERE account_id = ?",
                (self.account_id,),
            ).fetchone()
            if state is None:
                raise LedgerIntegrityError("Account projection is missing")

    def _event_exists(self, event_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM ledger_events WHERE event_id = ?", (event_id,)
        ).fetchone() is not None

    def _existing_event(self, event_id: str) -> Optional[tuple[str, dict[str, Any]]]:
        row = self._conn.execute(
            "SELECT event_type, payload_json FROM ledger_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            return None
        return str(row["event_type"]), json.loads(row["payload_json"])

    def _insert_event_locked(
        self,
        event_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        occurred_at: Optional[str],
    ) -> None:
        if not isinstance(event_id, str) or not event_id.strip():
            raise LedgerValidationError("event_id must be a non-empty string")
        timestamp = _utc_iso(occurred_at)
        previous = self._conn.execute(
            "SELECT event_hash FROM ledger_events ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous_hash = str(previous["event_hash"]) if previous else _ZERO_HASH
        body = {
            "account_id": self.account_id,
            "event_id": event_id,
            "event_type": event_type,
            "occurred_at": timestamp,
            "payload": dict(payload),
        }
        payload_json = _canonical(dict(payload))
        event_hash = hashlib.sha256(
            (previous_hash + _canonical(body)).encode("utf-8")
        ).hexdigest()
        self._conn.execute(
            """
            INSERT INTO ledger_events(
                event_id, account_id, event_type, occurred_at,
                payload_json, prev_hash, event_hash
            ) VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                self.account_id,
                event_type,
                timestamp,
                payload_json,
                previous_hash,
                event_hash,
            ),
        )

    def record_position_open(
        self,
        *,
        event_id: str,
        position_id: str,
        symbol: str,
        side: str,
        qty: Any,
        entry_price: Any,
        entry_fee: Any = "0",
        stop_price: Any | None = None,
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Record a new paper position. Returns False for a duplicate event_id."""
        if not isinstance(position_id, str) or not position_id.strip():
            raise LedgerValidationError("position_id must be a non-empty string")
        if not isinstance(symbol, str) or not symbol.strip():
            raise LedgerValidationError("symbol must be a non-empty string")
        side = str(side).upper()
        if side not in ("LONG", "SHORT"):
            raise LedgerValidationError("side must be LONG or SHORT")
        quantity = _decimal(qty, "qty")
        price = _decimal(entry_price, "entry_price")
        fee = _decimal(entry_fee, "entry_fee")
        if quantity <= 0 or price <= 0 or fee < 0:
            raise LedgerValidationError("qty and entry_price must be positive; entry_fee non-negative")
        stop = None if stop_price is None else _decimal(stop_price, "stop_price")
        if stop is not None:
            if stop <= 0:
                raise LedgerValidationError("stop_price must be positive")
            if (side == "LONG" and stop >= price) or (side == "SHORT" and stop <= price):
                raise LedgerValidationError("initial stop must be on the loss side of entry")

        timestamp = _utc_iso(occurred_at)
        payload = {
            "position_id": position_id.strip(),
            "symbol": symbol.strip().upper(),
            "side": side,
            "qty": _fmt(quantity),
            "entry_price": _fmt(price),
            "entry_fee": _fmt(fee),
            "cash_delta": _fmt(-fee),
            "stop_price": _fmt(stop) if stop is not None else None,
        }
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    if existing_type == "POSITION_OPENED" and existing_payload == payload:
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                exists = self._conn.execute(
                    "SELECT 1 FROM positions WHERE position_id = ?",
                    (position_id.strip(),),
                ).fetchone()
                if exists:
                    raise LedgerValidationError("position_id has already been used")
                self._insert_event_locked(event_id, "POSITION_OPENED", payload, timestamp)
                self._conn.execute(
                    """
                    INSERT INTO positions(
                        position_id, symbol, side, stop_price, stop_reason,
                        entry_price, original_qty, remaining_qty,
                        entry_fee_total, remaining_entry_fee,
                        realized_gross_pnl, exit_fees, funding_total, status,
                        opened_at, closed_at
                    ) VALUES(?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, NULL)
                    """,
                    (
                        payload["position_id"], payload["symbol"], side,
                        _fmt(stop) if stop is not None else None,
                        _fmt(price), _fmt(quantity), _fmt(quantity),
                        _fmt(fee), _fmt(fee), _fmt(Decimal("0")),
                        _fmt(Decimal("0")), _fmt(Decimal("0")), timestamp,
                    ),
                )
                state = self._conn.execute(
                    "SELECT cash, total_fees FROM account_state WHERE account_id = ?",
                    (self.account_id,),
                ).fetchone()
                cash = _decimal(state["cash"], "account cash") - fee
                if cash < 0:
                    raise LedgerValidationError("Entry fee would make account cash negative")
                fees = _decimal(state["total_fees"], "account fees") + fee
                self._conn.execute(
                    "UPDATE account_state SET cash = ?, total_fees = ? WHERE account_id = ?",
                    (_fmt(cash), _fmt(fees), self.account_id),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_position_close(
        self,
        *,
        event_id: str,
        position_id: str,
        qty: Any,
        exit_price: Any,
        exit_fee: Any = "0",
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Record a partial or final close; entry fees are allocated pro-rata."""
        quantity = _decimal(qty, "qty")
        price = _decimal(exit_price, "exit_price")
        fee = _decimal(exit_fee, "exit_fee")
        if quantity <= 0 or price <= 0 or fee < 0:
            raise LedgerValidationError("qty and exit_price must be positive; exit_fee non-negative")
        timestamp = _utc_iso(occurred_at)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    duplicate_fields = {
                        "position_id": position_id,
                        "qty": _fmt(quantity),
                        "exit_price": _fmt(price),
                        "exit_fee": _fmt(fee),
                    }
                    if (existing_type in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
                            and all(existing_payload.get(k) == v for k, v in duplicate_fields.items())):
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                row = self._conn.execute(
                    "SELECT * FROM positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None or row["status"] != "OPEN":
                    raise LedgerValidationError("position is missing or not open")

                remaining = _decimal(row["remaining_qty"], "remaining_qty")
                entry = _decimal(row["entry_price"], "entry_price")
                remaining_entry_fee = _decimal(
                    row["remaining_entry_fee"], "remaining_entry_fee"
                )
                if quantity > remaining:
                    raise LedgerValidationError("close quantity exceeds remaining position quantity")

                if quantity == remaining:
                    entry_fee_allocated = remaining_entry_fee
                else:
                    entry_fee_allocated = remaining_entry_fee * quantity / remaining

                if row["side"] == "LONG":
                    gross = (price - entry) * quantity
                else:
                    gross = (entry - price) * quantity
                event_net = gross - fee - entry_fee_allocated
                cash_delta = gross - fee
                remaining_after = remaining - quantity
                entry_fee_after = remaining_entry_fee - entry_fee_allocated
                closed = remaining_after == 0
                event_type = "POSITION_CLOSED" if closed else "POSITION_PARTIALLY_CLOSED"
                payload = {
                    "position_id": position_id,
                    "qty": _fmt(quantity),
                    "exit_price": _fmt(price),
                    "gross_pnl": _fmt(gross),
                    "exit_fee": _fmt(fee),
                    "entry_fee_allocated": _fmt(entry_fee_allocated),
                    "event_net_pnl": _fmt(event_net),
                    "cash_delta": _fmt(cash_delta),
                    "remaining_qty_after": _fmt(remaining_after),
                    "remaining_entry_fee_after": _fmt(entry_fee_after),
                    "closed": closed,
                }
                self._insert_event_locked(event_id, event_type, payload, timestamp)

                realized_gross = _decimal(row["realized_gross_pnl"], "realized_gross_pnl") + gross
                exit_fees = _decimal(row["exit_fees"], "exit_fees") + fee
                self._conn.execute(
                    """
                    UPDATE positions
                    SET remaining_qty = ?, remaining_entry_fee = ?,
                        realized_gross_pnl = ?, exit_fees = ?,
                        status = ?, closed_at = ?
                    WHERE position_id = ?
                    """,
                    (
                        _fmt(remaining_after), _fmt(entry_fee_after),
                        _fmt(realized_gross), _fmt(exit_fees),
                        "CLOSED" if closed else "OPEN",
                        timestamp if closed else None,
                        position_id,
                    ),
                )
                state = self._conn.execute(
                    """
                    SELECT cash, realized_net_pnl, total_fees
                    FROM account_state WHERE account_id = ?
                    """,
                    (self.account_id,),
                ).fetchone()
                cash = _decimal(state["cash"], "account cash") + cash_delta
                realized = _decimal(state["realized_net_pnl"], "realized_net_pnl") + event_net
                fees = _decimal(state["total_fees"], "account fees") + fee
                self._conn.execute(
                    """
                    UPDATE account_state
                    SET cash = ?, realized_net_pnl = ?, total_fees = ?
                    WHERE account_id = ?
                    """,
                    (_fmt(cash), _fmt(realized), _fmt(fees), self.account_id),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_position_stop_update(
        self,
        *,
        event_id: str,
        position_id: str,
        new_stop_price: Any,
        reason: str,
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Persist a protective-stop change; stops may tighten but never loosen."""
        new_stop = _decimal(new_stop_price, "new_stop_price")
        if new_stop <= 0:
            raise LedgerValidationError("new_stop_price must be positive")
        if not isinstance(reason, str) or not reason.strip():
            raise LedgerValidationError("stop update reason must be non-empty")
        timestamp = _utc_iso(occurred_at)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    duplicate_payload = {
                        "position_id": position_id,
                        "new_stop_price": _fmt(new_stop),
                        "reason": reason.strip(),
                    }
                    if (existing_type == "POSITION_STOP_UPDATED"
                            and all(existing_payload.get(k) == v for k, v in duplicate_payload.items())):
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")

                row = self._conn.execute(
                    "SELECT * FROM positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None or row["status"] != "OPEN":
                    raise LedgerValidationError("stop update position is missing or not open")
                entry = _decimal(row["entry_price"], "entry_price")
                old_stop = (
                    _decimal(row["stop_price"], "old_stop_price")
                    if row["stop_price"] is not None else None
                )
                side = str(row["side"])
                if old_stop is None:
                    if ((side == "LONG" and new_stop >= entry)
                            or (side == "SHORT" and new_stop <= entry)):
                        raise LedgerValidationError("initial protective stop is on the wrong side")
                elif ((side == "LONG" and new_stop <= old_stop)
                        or (side == "SHORT" and new_stop >= old_stop)):
                    raise LedgerValidationError("protective stop may tighten but cannot loosen")

                payload = {
                    "position_id": position_id,
                    "old_stop_price": _fmt(old_stop) if old_stop is not None else None,
                    "new_stop_price": _fmt(new_stop),
                    "reason": reason.strip(),
                }
                self._insert_event_locked(
                    event_id, "POSITION_STOP_UPDATED", payload, timestamp
                )
                self._conn.execute(
                    "UPDATE positions SET stop_price = ?, stop_reason = ? WHERE position_id = ?",
                    (_fmt(new_stop), reason.strip(), position_id),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_risk_state(
        self,
        *,
        event_id: str,
        state: Mapping[str, Any],
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Append a durable risk-latch/equity-reference snapshot for restart recovery."""
        if not isinstance(state, Mapping):
            raise LedgerValidationError("risk state must be a mapping")
        payload = {"state": dict(state)}
        timestamp = _utc_iso(occurred_at)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    if existing_type == "RISK_STATE_SNAPSHOT" and existing_payload == payload:
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                self._insert_event_locked(
                    event_id, "RISK_STATE_SNAPSHOT", payload, timestamp
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def latest_risk_state(self) -> Optional[dict[str, Any]]:
        """Return the most recently persisted risk state, if one exists."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT payload_json FROM ledger_events
                WHERE event_type = 'RISK_STATE_SNAPSHOT'
                ORDER BY sequence DESC LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        state = payload.get("state")
        return dict(state) if isinstance(state, dict) else None

    def record_funding(
        self,
        *,
        event_id: str,
        amount: Any,
        position_id: Optional[str] = None,
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Record signed funding cash flow; positive is received, negative is paid."""
        funding = _decimal(amount, "funding amount")
        timestamp = _utc_iso(occurred_at)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    duplicate_payload = {
                        "position_id": position_id,
                        "amount": _fmt(funding),
                        "cash_delta": _fmt(funding),
                    }
                    if existing_type == "FUNDING_APPLIED" and existing_payload == duplicate_payload:
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                if position_id is not None:
                    row = self._conn.execute(
                        "SELECT funding_total, status FROM positions WHERE position_id = ?",
                        (position_id,),
                    ).fetchone()
                    if row is None or row["status"] != "OPEN":
                        raise LedgerValidationError("funding position is missing or not open")
                    new_funding = _decimal(row["funding_total"], "funding_total") + funding
                    self._conn.execute(
                        "UPDATE positions SET funding_total = ? WHERE position_id = ?",
                        (_fmt(new_funding), position_id),
                    )
                payload = {
                    "position_id": position_id,
                    "amount": _fmt(funding),
                    "cash_delta": _fmt(funding),
                }
                self._insert_event_locked(event_id, "FUNDING_APPLIED", payload, timestamp)
                state = self._conn.execute(
                    """
                    SELECT cash, realized_net_pnl
                    FROM account_state WHERE account_id = ?
                    """,
                    (self.account_id,),
                ).fetchone()
                cash = _decimal(state["cash"], "account cash") + funding
                realized = _decimal(state["realized_net_pnl"], "realized_net_pnl") + funding
                self._conn.execute(
                    """
                    UPDATE account_state
                    SET cash = ?, realized_net_pnl = ?
                    WHERE account_id = ?
                    """,
                    (_fmt(cash), _fmt(realized), self.account_id),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def snapshot(self, mark_prices: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        """Return an account projection; equity is None if any open mark is missing."""
        marks = {
            str(symbol).upper(): _decimal(value, f"mark price for {symbol}")
            for symbol, value in (mark_prices or {}).items()
        }
        for symbol, price in marks.items():
            if price <= 0:
                raise LedgerValidationError(f"mark price for {symbol} must be positive")

        with self._lock:
            state = self._conn.execute(
                "SELECT * FROM account_state WHERE account_id = ?",
                (self.account_id,),
            ).fetchone()
            rows = self._conn.execute(
                "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at, position_id"
            ).fetchall()

        initial = _decimal(state["initial_balance"], "initial_balance")
        cash = _decimal(state["cash"], "cash")
        realized = _decimal(state["realized_net_pnl"], "realized_net_pnl")
        total_fees = _decimal(state["total_fees"], "total_fees")
        gross_unrealized = Decimal("0")
        net_unrealized = Decimal("0")
        missing: list[str] = []
        open_positions: list[dict[str, Any]] = []

        for row in rows:
            symbol = str(row["symbol"])
            entry = _decimal(row["entry_price"], "entry_price")
            qty = _decimal(row["remaining_qty"], "remaining_qty")
            remaining_entry_fee = _decimal(
                row["remaining_entry_fee"], "remaining_entry_fee"
            )
            stop = (
                _decimal(row["stop_price"], "stop_price")
                if row["stop_price"] is not None else None
            )
            if stop is None:
                stop_risk = None
            elif row["side"] == "LONG":
                stop_risk = max(Decimal("0"), entry - stop) * qty
            else:
                stop_risk = max(Decimal("0"), stop - entry) * qty
            mark = marks.get(symbol)
            if mark is None:
                missing.append(symbol)
                gross_pnl = None
                net_pnl = None
            else:
                if row["side"] == "LONG":
                    gross_pnl = (mark - entry) * qty
                else:
                    gross_pnl = (entry - mark) * qty
                net_pnl = gross_pnl - remaining_entry_fee
                gross_unrealized += gross_pnl
                net_unrealized += net_pnl
            open_positions.append(
                {
                    "position_id": str(row["position_id"]),
                    "symbol": symbol,
                    "side": str(row["side"]),
                    "entry_price": _fmt(entry),
                    "remaining_qty": _fmt(qty),
                    "stop_price": _fmt(stop) if stop is not None else None,
                    "stop_reason": row["stop_reason"],
                    "stop_risk_usdt": _fmt(stop_risk) if stop_risk is not None else None,
                    "mark_price": _fmt(mark) if mark is not None else None,
                    "gross_unrealized_pnl": _fmt(gross_pnl) if gross_pnl is not None else None,
                    "unrealized_net_pnl": _fmt(net_pnl) if net_pnl is not None else None,
                    "remaining_entry_fee": _fmt(remaining_entry_fee),
                    "funding_total": str(row["funding_total"]),
                }
            )

        complete_marks = not missing
        equity = cash + gross_unrealized if complete_marks else None
        total_pnl = equity - initial if equity is not None else None
        return {
            "account_id": self.account_id,
            "initial_balance": _fmt(initial),
            "cash": _fmt(cash),
            "realized_net_pnl": _fmt(realized),
            "unrealized_net_pnl": _fmt(net_unrealized) if complete_marks else None,
            "unrealized_gross_pnl": _fmt(gross_unrealized) if complete_marks else None,
            "equity": _fmt(equity) if equity is not None else None,
            "total_pnl": _fmt(total_pnl) if total_pnl is not None else None,
            "total_fees": _fmt(total_fees),
            "open_position_count": len(rows),
            "open_positions": open_positions,
            "missing_mark_symbols": sorted(set(missing)),
            "accounting_complete": complete_marks,
        }

    def reconcile_cash(
        self,
        external_cash: Any,
        tolerance: Any = "0.00000001",
    ) -> dict[str, str | bool]:
        """Compare a legacy/external cash value with the ledger projection."""
        external = _decimal(external_cash, "external_cash")
        allowed = _decimal(tolerance, "tolerance")
        if allowed < 0:
            raise LedgerValidationError("tolerance cannot be negative")
        with self._lock:
            row = self._conn.execute(
                "SELECT cash FROM account_state WHERE account_id = ?",
                (self.account_id,),
            ).fetchone()
        ledger_cash = _decimal(row["cash"], "ledger cash")
        difference = external - ledger_cash
        return {
            "matches": abs(difference) <= allowed,
            "ledger_cash": _fmt(ledger_cash),
            "external_cash": _fmt(external),
            "difference": _fmt(difference),
            "tolerance": _fmt(allowed),
        }

    def get_event(self, event_id: str) -> Optional[dict[str, Any]]:
        """Read one immutable ledger event by its idempotency key."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT sequence, event_id, event_type, occurred_at,
                       payload_json, prev_hash AS previous_hash, event_hash
                FROM ledger_events WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "sequence": int(row["sequence"]),
            "event_id": str(row["event_id"]),
            "event_type": str(row["event_type"]),
            "occurred_at": str(row["occurred_at"]),
            "payload": json.loads(row["payload_json"]),
            "previous_hash": str(row["previous_hash"]),
            "event_hash": str(row["event_hash"]),
        }

    def events(self) -> list[dict[str, Any]]:
        """Return a read-only copy of the ordered event stream."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ledger_events ORDER BY sequence"
            ).fetchall()
        return [
            {
                "sequence": int(row["sequence"]),
                "event_id": str(row["event_id"]),
                "account_id": str(row["account_id"]),
                "event_type": str(row["event_type"]),
                "occurred_at": str(row["occurred_at"]),
                "payload": json.loads(row["payload_json"]),
                "prev_hash": str(row["prev_hash"]),
                "event_hash": str(row["event_hash"]),
            }
            for row in rows
        ]

    def verify_integrity(self) -> bool:
        """Verify the hash chain and replay both account and position projections."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ledger_events ORDER BY sequence"
            ).fetchall()
            meta_balance = self._meta("initial_balance")
            if meta_balance is None:
                raise LedgerIntegrityError("Initial balance metadata is missing")
            initial = _decimal(meta_balance, "initial_balance")
            if not rows:
                raise LedgerIntegrityError("Ledger has no initialization event")

            if rows[0]["event_type"] != "ACCOUNT_INITIALIZED":
                raise LedgerIntegrityError("Account initialization must be the first ledger event")
            previous_hash = _ZERO_HASH
            replayed_positions: dict[str, dict[str, Any]] = {}
            cash = initial
            realized = Decimal("0")
            total_fees = Decimal("0")
            init_count = 0

            for row in rows:
                if row["account_id"] != self.account_id:
                    raise LedgerIntegrityError("Event belongs to a different account")
                if row["prev_hash"] != previous_hash:
                    raise LedgerIntegrityError("Ledger hash-chain predecessor mismatch")
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError) as exc:
                    raise LedgerIntegrityError("Event payload is not valid JSON") from exc
                body = {
                    "account_id": self.account_id,
                    "event_id": row["event_id"],
                    "event_type": row["event_type"],
                    "occurred_at": row["occurred_at"],
                    "payload": payload,
                }
                expected_hash = hashlib.sha256(
                    (previous_hash + _canonical(body)).encode("utf-8")
                ).hexdigest()
                if expected_hash != row["event_hash"]:
                    raise LedgerIntegrityError("Ledger event hash mismatch")
                previous_hash = str(row["event_hash"])

                event_type = str(row["event_type"])
                if event_type == "ACCOUNT_INITIALIZED":
                    init_count += 1
                    if init_count != 1 or row["sequence"] != rows[0]["sequence"]:
                        raise LedgerIntegrityError("Account initialization event is out of order")
                    event_balance = _decimal(payload.get("initial_balance"), "event initial_balance")
                    if event_balance != initial:
                        raise LedgerIntegrityError("Initial balance event does not match metadata")
                    continue

                if event_type == "POSITION_OPENED":
                    position_id = str(payload["position_id"])
                    if position_id in replayed_positions:
                        raise LedgerIntegrityError("Duplicate position-open event")
                    fee = _decimal(payload["entry_fee"], "entry_fee")
                    quantity = _decimal(payload["qty"], "qty")
                    entry_price = _decimal(payload["entry_price"], "entry_price")
                    raw_stop = payload.get("stop_price")
                    stop_price = _decimal(raw_stop, "stop_price") if raw_stop is not None else None
                    if _decimal(payload["cash_delta"], "open cash_delta") != -fee:
                        raise LedgerIntegrityError("Position-open cash delta does not reconcile")
                    if quantity <= 0 or entry_price <= 0 or fee < 0:
                        raise LedgerIntegrityError("Position-open quantity, price, or fee is invalid")
                    if stop_price is not None and (
                        stop_price <= 0
                        or (payload["side"] == "LONG" and stop_price >= entry_price)
                        or (payload["side"] == "SHORT" and stop_price <= entry_price)
                    ):
                        raise LedgerIntegrityError("Initial protective stop is invalid")
                    replayed_positions[position_id] = {
                        "position_id": position_id,
                        "symbol": str(payload["symbol"]),
                        "side": str(payload["side"]),
                        "stop_price": stop_price,
                        "stop_reason": None,
                        "entry_price": entry_price,
                        "original_qty": quantity,
                        "remaining_qty": quantity,
                        "entry_fee_total": fee,
                        "remaining_entry_fee": fee,
                        "realized_gross_pnl": Decimal("0"),
                        "exit_fees": Decimal("0"),
                        "funding_total": Decimal("0"),
                        "status": "OPEN",
                        "opened_at": str(row["occurred_at"]),
                        "closed_at": None,
                    }
                    cash -= fee
                    total_fees += fee
                    continue

                if event_type in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED"):
                    position_id = str(payload["position_id"])
                    position = replayed_positions.get(position_id)
                    if position is None or position["status"] != "OPEN":
                        raise LedgerIntegrityError("Close event references a non-open position")
                    quantity = _decimal(payload["qty"], "close qty")
                    exit_price = _decimal(payload["exit_price"], "exit_price")
                    exit_fee = _decimal(payload["exit_fee"], "exit_fee")
                    entry_fee_allocated = _decimal(
                        payload["entry_fee_allocated"], "entry_fee_allocated"
                    )
                    remaining = position["remaining_qty"]
                    if quantity <= 0 or quantity > remaining:
                        raise LedgerIntegrityError("Close event quantity is invalid")
                    expected_entry_fee = (
                        position["remaining_entry_fee"]
                        if quantity == remaining
                        else position["remaining_entry_fee"] * quantity / remaining
                    )
                    if entry_fee_allocated != expected_entry_fee:
                        raise LedgerIntegrityError("Entry-fee allocation does not reconcile")
                    if position["side"] == "LONG":
                        gross = (exit_price - position["entry_price"]) * quantity
                    else:
                        gross = (position["entry_price"] - exit_price) * quantity
                    event_net = gross - exit_fee - entry_fee_allocated
                    if _decimal(payload["gross_pnl"], "gross_pnl") != gross:
                        raise LedgerIntegrityError("Close-event gross PnL does not reconcile")
                    if _decimal(payload["event_net_pnl"], "event_net_pnl") != event_net:
                        raise LedgerIntegrityError("Close-event net PnL does not reconcile")
                    if _decimal(payload["cash_delta"], "close cash_delta") != gross - exit_fee:
                        raise LedgerIntegrityError("Close-event cash delta does not reconcile")

                    position["remaining_qty"] -= quantity
                    position["remaining_entry_fee"] -= entry_fee_allocated
                    position["realized_gross_pnl"] += gross
                    position["exit_fees"] += exit_fee
                    cash += gross - exit_fee
                    realized += event_net
                    total_fees += exit_fee
                    closed = position["remaining_qty"] == 0
                    if bool(payload["closed"]) != closed:
                        raise LedgerIntegrityError("Close-event status does not reconcile")
                    expected_type = "POSITION_CLOSED" if closed else "POSITION_PARTIALLY_CLOSED"
                    if event_type != expected_type:
                        raise LedgerIntegrityError("Close-event type does not match remaining quantity")
                    if _decimal(payload["remaining_qty_after"], "remaining_qty_after") != position["remaining_qty"]:
                        raise LedgerIntegrityError("Remaining position quantity does not reconcile")
                    if _decimal(payload["remaining_entry_fee_after"], "remaining_entry_fee_after") != position["remaining_entry_fee"]:
                        raise LedgerIntegrityError("Remaining entry fee does not reconcile")
                    if closed:
                        position["status"] = "CLOSED"
                        position["closed_at"] = str(row["occurred_at"])
                    continue

                if event_type == "POSITION_STOP_UPDATED":
                    position_id = str(payload["position_id"])
                    position = replayed_positions.get(position_id)
                    if position is None or position["status"] != "OPEN":
                        raise LedgerIntegrityError("Stop update references a non-open position")
                    old_raw = payload.get("old_stop_price")
                    old_stop = _decimal(old_raw, "old stop") if old_raw is not None else None
                    new_stop = _decimal(payload["new_stop_price"], "new stop")
                    reason = str(payload.get("reason", "")).strip()
                    if new_stop <= 0 or not reason:
                        raise LedgerIntegrityError("Stop update value or reason is invalid")
                    if old_stop != position["stop_price"]:
                        raise LedgerIntegrityError("Stop update old value does not match prior state")
                    if old_stop is None:
                        if ((position["side"] == "LONG" and new_stop >= position["entry_price"])
                                or (position["side"] == "SHORT" and new_stop <= position["entry_price"])):
                            raise LedgerIntegrityError("Initial protective stop is on the wrong side")
                    elif ((position["side"] == "LONG" and new_stop <= old_stop)
                            or (position["side"] == "SHORT" and new_stop >= old_stop)):
                        raise LedgerIntegrityError("Protective stop update loosens risk")
                    position["stop_price"] = new_stop
                    position["stop_reason"] = reason
                    continue

                if event_type == "RISK_STATE_SNAPSHOT":
                    state = payload.get("state")
                    if not isinstance(state, dict):
                        raise LedgerIntegrityError("Risk-state event payload is invalid")
                    for field in ("current_equity", "peak_equity", "daily_start_equity"):
                        _decimal(state.get(field), f"risk state {field}")
                    if (not isinstance(state.get("emergency_stop_latched"), bool)
                            or not isinstance(state.get("daily_loss_paused"), bool)):
                        raise LedgerIntegrityError("Risk-state latch values are invalid")
                    raw_day = state.get("utc_day")
                    if raw_day is not None:
                        try:
                            datetime.fromisoformat(str(raw_day))
                        except ValueError as exc:
                            raise LedgerIntegrityError("Risk-state UTC day is invalid") from exc
                    continue

                if event_type == "FUNDING_APPLIED":
                    amount = _decimal(payload["amount"], "funding amount")
                    if _decimal(payload["cash_delta"], "funding cash_delta") != amount:
                        raise LedgerIntegrityError("Funding cash delta does not reconcile")
                    position_id = payload.get("position_id")
                    if position_id is not None:
                        position = replayed_positions.get(str(position_id))
                        if position is None or position["status"] != "OPEN":
                            raise LedgerIntegrityError("Funding event references a non-open position")
                        position["funding_total"] += amount
                    cash += amount
                    realized += amount
                    continue

                raise LedgerIntegrityError(f"Unknown event type: {event_type}")

            if init_count != 1:
                raise LedgerIntegrityError("Ledger must contain exactly one account initialization event")

            state = self._conn.execute(
                "SELECT * FROM account_state WHERE account_id = ?",
                (self.account_id,),
            ).fetchone()
            if state is None:
                raise LedgerIntegrityError("Account projection is missing")
            if _decimal(state["initial_balance"], "projection initial balance") != initial:
                raise LedgerIntegrityError("Account initial balance projection mismatch")
            if _decimal(state["cash"], "projection cash") != cash:
                raise LedgerIntegrityError("Account cash projection mismatch")
            if _decimal(state["realized_net_pnl"], "projection realized PnL") != realized:
                raise LedgerIntegrityError("Account realized PnL projection mismatch")
            if _decimal(state["total_fees"], "projection total fees") != total_fees:
                raise LedgerIntegrityError("Account fee projection mismatch")

            projection_rows = self._conn.execute(
                "SELECT * FROM positions ORDER BY position_id"
            ).fetchall()
            if len(projection_rows) != len(replayed_positions):
                raise LedgerIntegrityError("Position projection count mismatch")
            for row in projection_rows:
                expected = replayed_positions.get(str(row["position_id"]))
                if expected is None:
                    raise LedgerIntegrityError("Unexpected position projection")
                text_fields = (
                    "symbol", "side", "status", "opened_at", "closed_at", "stop_reason",
                )
                for field in text_fields:
                    if row[field] != expected[field]:
                        raise LedgerIntegrityError(f"Position projection mismatch: {field}")
                decimal_fields = (
                    "entry_price", "original_qty", "remaining_qty",
                    "entry_fee_total", "remaining_entry_fee",
                    "realized_gross_pnl", "exit_fees", "funding_total",
                )
                for field in decimal_fields:
                    if _decimal(row[field], f"projection {field}") != expected[field]:
                        raise LedgerIntegrityError(f"Position projection mismatch: {field}")
                projected_stop = (
                    _decimal(row["stop_price"], "projection stop_price")
                    if row["stop_price"] is not None else None
                )
                if projected_stop != expected["stop_price"]:
                    raise LedgerIntegrityError("Position projection mismatch: stop_price")

            return True

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "AccountingLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()
