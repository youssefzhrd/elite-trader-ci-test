"""Tests for the v10 append-only accounting ledger."""
import os
import sqlite3
import tempfile
import unittest

from elite_trader_v10.accounting import (
    AccountingLedger,
    LedgerIntegrityError,
    LedgerValidationError,
)
from elite_trader_v10.risk import RiskGovernor
from datetime import datetime, timezone


class AccountingLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "accounting.sqlite3")

    def make_ledger(self, balance="1000"):
        ledger = AccountingLedger(self.path, "paper-account", balance)
        self.addCleanup(ledger.close)
        return ledger

    def test_partial_and_final_closes_reconcile_exactly(self):
        ledger = self.make_ledger("1000")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
        )
        opened = ledger.snapshot({"BTCUSDT": "110"})
        self.assertEqual(opened["cash"], "999.9")
        self.assertEqual(opened["unrealized_net_pnl"], "9.9")
        self.assertEqual(opened["equity"], "1009.9")
        self.assertEqual(opened["total_pnl"], "9.9")

        ledger.record_position_close(
            event_id="close-partial-1",
            position_id="position-1",
            qty="0.5",
            exit_price="110",
            exit_fee="0.055",
        )
        partial = ledger.snapshot({"BTCUSDT": "120"})
        self.assertEqual(partial["realized_net_pnl"], "4.895")
        self.assertEqual(partial["unrealized_net_pnl"], "9.95")
        self.assertEqual(partial["equity"], "1014.845")

        ledger.record_position_close(
            event_id="close-final-1",
            position_id="position-1",
            qty="0.5",
            exit_price="120",
            exit_fee="0.06",
        )
        final = ledger.snapshot({})
        self.assertEqual(final["cash"], "1014.785")
        self.assertEqual(final["realized_net_pnl"], "14.785")
        self.assertEqual(final["unrealized_net_pnl"], "0")
        self.assertEqual(final["equity"], "1014.785")
        self.assertEqual(final["total_pnl"], "14.785")
        self.assertEqual(final["total_fees"], "0.215")
        self.assertEqual(final["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

        close_events = [
            event for event in ledger.events()
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
        ]
        event_pnl = sum(
            (sqlite_decimal(event["payload"]["event_net_pnl"]) for event in close_events),
            sqlite_decimal("0"),
        )
        self.assertEqual(str(event_pnl), "14.785")

    def test_missing_mark_never_reports_complete_equity(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="ETHUSDT",
            side="SHORT",
            qty="2",
            entry_price="50",
            entry_fee="0.02",
        )
        snapshot = ledger.snapshot({})
        self.assertFalse(snapshot["accounting_complete"])
        self.assertIsNone(snapshot["equity"])
        self.assertIsNone(snapshot["total_pnl"])
        self.assertEqual(snapshot["missing_mark_symbols"], ["ETHUSDT"])

    def test_get_event_reads_persisted_previous_hash_column(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-event",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
        )
        event = ledger.get_event("open-event")
        self.assertIsNotNone(event)
        self.assertEqual(event["previous_hash"], ledger.events()[1]["prev_hash"])
        self.assertEqual(event["event_id"], "open-event")

    def test_duplicate_event_is_idempotent(self):
        ledger = self.make_ledger("100")
        self.assertTrue(ledger.record_position_open(
            event_id="same-event",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        ))
        self.assertFalse(ledger.record_position_open(
            event_id="same-event",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="same-event",
                position_id="position-2",
                symbol="ETHUSDT",
                side="SHORT",
                qty="1",
                entry_price="10",
                entry_fee="0.01",
            )
        snapshot = ledger.snapshot({"BTCUSDT": "10"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["cash"], "99.99")
        self.assertTrue(ledger.verify_integrity())

    def test_close_and_funding_event_ids_are_idempotent_but_conflicts_fail(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        self.assertTrue(ledger.record_funding(
            event_id="funding-1", position_id="position-1", amount="-0.1"
        ))
        self.assertFalse(ledger.record_funding(
            event_id="funding-1", position_id="position-1", amount="-0.1"
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_funding(
                event_id="funding-1", position_id="position-1", amount="-0.2"
            )

        self.assertTrue(ledger.record_position_close(
            event_id="close-1", position_id="position-1",
            qty="1", exit_price="11", exit_fee="0.01",
        ))
        self.assertFalse(ledger.record_position_close(
            event_id="close-1", position_id="position-1",
            qty="1", exit_price="11", exit_fee="0.01",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_close(
                event_id="close-1", position_id="position-1",
                qty="1", exit_price="12", exit_fee="0.01",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_entry_fee_cannot_overdraw_account_cash(self):
        ledger = self.make_ledger("0.05")
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="open-too-expensive",
                position_id="position-1",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="10",
                entry_fee="0.1",
            )
        snapshot = ledger.snapshot({})
        self.assertEqual(snapshot["cash"], "0.05")
        self.assertEqual(snapshot["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_over_close_is_rejected_without_mutation(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        before = ledger.snapshot({"BTCUSDT": "10"})
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_close(
                event_id="bad-close",
                position_id="position-1",
                qty="1.1",
                exit_price="11",
                exit_fee="0.01",
            )
        after = ledger.snapshot({"BTCUSDT": "10"})
        self.assertEqual(before, after)
        self.assertTrue(ledger.verify_integrity())

    def test_funding_is_reconciled_to_cash_and_realized_pnl(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.1",
        )
        ledger.record_funding(
            event_id="funding-1",
            position_id="position-1",
            amount="-0.5",
        )
        snapshot = ledger.snapshot({"BTCUSDT": "10"})
        self.assertEqual(snapshot["cash"], "99.4")
        self.assertEqual(snapshot["realized_net_pnl"], "-0.5")
        self.assertEqual(snapshot["unrealized_net_pnl"], "-0.1")
        self.assertEqual(snapshot["equity"], "99.4")
        self.assertEqual(snapshot["total_pnl"], "-0.6")
        self.assertTrue(ledger.verify_integrity())

    def test_hash_chain_detects_event_tampering(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        ledger._conn.execute("DROP TRIGGER ledger_events_no_update")
        ledger._conn.execute(
            "UPDATE ledger_events SET payload_json = '{}' WHERE event_id = 'open-1'"
        )
        with self.assertRaises(LedgerIntegrityError):
            ledger.verify_integrity()

    def test_projection_tampering_is_detected_by_event_replay(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        ledger._conn.execute(
            "UPDATE positions SET remaining_qty = '0.5' WHERE position_id = 'position-1'"
        )
        with self.assertRaises(LedgerIntegrityError):
            ledger.verify_integrity()

    def test_long_protective_stop_risk_and_tightening_are_persisted(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
        )
        initial = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(initial["open_positions"][0]["stop_risk_usdt"], "4")
        self.assertEqual(initial["open_positions"][0]["stop_price"], "98")

        self.assertTrue(ledger.record_position_stop_update(
            event_id="stop-1",
            position_id="position-1",
            new_stop_price="99",
            reason="trailing stop tightened",
        ))
        tightened = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(tightened["open_positions"][0]["stop_risk_usdt"], "2")
        self.assertEqual(tightened["open_positions"][0]["stop_reason"], "trailing stop tightened")
        self.assertFalse(ledger.record_position_stop_update(
            event_id="stop-1",
            position_id="position-1",
            new_stop_price="99",
            reason="trailing stop tightened",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_stop_update(
                event_id="stop-loosen",
                position_id="position-1",
                new_stop_price="98",
                reason="invalid loosening",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_short_protective_stop_tightens_downward(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-short",
            position_id="short-1",
            symbol="ETHUSDT",
            side="SHORT",
            qty="2",
            entry_price="100",
            stop_price="102",
        )
        self.assertEqual(
            ledger.snapshot({"ETHUSDT": "100"})["open_positions"][0]["stop_risk_usdt"],
            "4",
        )
        ledger.record_position_stop_update(
            event_id="short-stop-1",
            position_id="short-1",
            new_stop_price="101",
            reason="short trail",
        )
        self.assertEqual(
            ledger.snapshot({"ETHUSDT": "100"})["open_positions"][0]["stop_risk_usdt"],
            "2",
        )
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_stop_update(
                event_id="short-stop-loosen",
                position_id="short-1",
                new_stop_price="102",
                reason="invalid loosening",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_open_position_rejects_initial_stop_on_wrong_side(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="bad-open",
                position_id="position-1",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="100",
                stop_price="101",
            )
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_reopen_replays_persisted_account_and_position_state(self):
        ledger = self.make_ledger("250")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="SHORT",
            qty="2",
            entry_price="100",
            entry_fee="0.2",
            stop_price="102",
        )
        ledger.record_position_close(
            event_id="close-1",
            position_id="position-1",
            qty="1",
            exit_price="90",
            exit_fee="0.09",
        )

        reopened = AccountingLedger(self.path, "paper-account")
        self.addCleanup(reopened.close)
        snapshot = reopened.snapshot({"BTCUSDT": "95"})
        self.assertTrue(reopened.verify_integrity())
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["open_positions"][0]["stop_price"], "102")
        self.assertEqual(snapshot["open_positions"][0]["stop_risk_usdt"], "2")
        self.assertEqual(snapshot["cash"], "259.71")
        self.assertEqual(snapshot["realized_net_pnl"], "9.81")
        self.assertEqual(snapshot["unrealized_net_pnl"], "4.9")
        self.assertEqual(snapshot["equity"], "264.71")
        self.assertEqual(snapshot["total_pnl"], "14.71")

    def test_risk_latch_snapshot_is_durable_and_idempotent(self):
        ledger = self.make_ledger("100")
        governor = RiskGovernor()
        governor.update_equity(
            "85",
            at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        )
        state = governor.state_dict()
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-state-1", state=state
        ))
        self.assertFalse(ledger.record_risk_state(
            event_id="risk-state-1", state=state
        ))
        conflicting = dict(state)
        conflicting["emergency_stop_latched"] = False
        with self.assertRaises(LedgerValidationError):
            ledger.record_risk_state(
                event_id="risk-state-1", state=conflicting
            )

        persisted = ledger.latest_risk_state()
        self.assertEqual(persisted, state)
        reopened = AccountingLedger(self.path, "paper-account")
        self.addCleanup(reopened.close)
        restored = RiskGovernor()
        restored.restore_state(reopened.latest_risk_state())
        status = restored.update_equity(
            "100",
            at=datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(status.emergency_stop_latched)
        self.assertTrue(reopened.verify_integrity())

    def test_external_cash_reconciliation_reports_difference(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.1",
        )
        matched = ledger.reconcile_cash("99.9")
        mismatched = ledger.reconcile_cash("99.8")
        self.assertTrue(matched["matches"])
        self.assertFalse(mismatched["matches"])
        self.assertEqual(mismatched["difference"], "-0.1")

    def test_schema_v1_migrates_protective_stop_columns(self):
        ledger = AccountingLedger(self.path, "paper-account", "100")
        ledger.record_position_open(
            event_id="legacy-open",
            position_id="legacy-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
        )
        ledger.close()

        connection = sqlite3.connect(self.path)
        try:
            connection.execute("ALTER TABLE positions DROP COLUMN stop_reason")
            connection.execute("ALTER TABLE positions DROP COLUMN stop_price")
            connection.execute(
                "UPDATE meta SET value = '1' WHERE key = 'schema_version'"
            )
            connection.commit()
        finally:
            connection.close()

        migrated = AccountingLedger(self.path, "paper-account")
        self.addCleanup(migrated.close)
        snapshot = migrated.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertIsNone(snapshot["open_positions"][0]["stop_price"])
        self.assertTrue(migrated.verify_integrity())

    def test_initial_balance_cannot_be_silently_changed(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(LedgerValidationError):
            AccountingLedger(self.path, "paper-account", "200")

    def test_ledger_events_are_append_only(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(sqlite3.IntegrityError):
            ledger._conn.execute(
                "UPDATE ledger_events SET payload_json = '{}' WHERE event_id LIKE 'account-init:%'"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id LIKE 'account-init:%'"
            )


def sqlite_decimal(value):
    from decimal import Decimal
    return Decimal(str(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)
