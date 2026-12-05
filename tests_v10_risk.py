"""Tests for immutable v10 risk controls."""
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import unittest

from elite_trader_v10.risk import (
    OpenPositionRisk,
    RiskConfig,
    RiskGovernor,
)


class RiskGovernorTests(unittest.TestCase):
    def test_default_profile_matches_approved_paper_limits_and_is_immutable(self):
        config = RiskConfig()
        self.assertEqual(config.initial_balance, __import__("decimal").Decimal("100"))
        self.assertEqual(config.risk_per_trade_pct, __import__("decimal").Decimal("0.0035"))
        self.assertEqual(config.max_portfolio_stop_risk_pct, __import__("decimal").Decimal("0.05"))
        self.assertEqual(config.max_daily_loss_pct, __import__("decimal").Decimal("0.50"))
        self.assertEqual(config.emergency_drawdown_pct, __import__("decimal").Decimal("0.15"))
        self.assertEqual(config.max_leverage, __import__("decimal").Decimal("3"))
        self.assertEqual(config.max_daily_trades, 0)
        self.assertEqual(config.max_same_symbol, 0)
        self.assertEqual(config.correlation_limit, 0)
        with self.assertRaises(FrozenInstanceError):
            config.risk_per_trade_pct = __import__("decimal").Decimal("0.5")

    def test_per_trade_risk_caps_requested_notional(self):
        governor = RiskGovernor()
        decision = governor.approve_entry(
            symbol="btcusdt",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            requested_notional="100",
        )
        self.assertTrue(decision.approved)
        self.assertEqual(decision.reason, "APPROVED_CAPPED")
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("17.5"))
        self.assertEqual(decision.quantity, __import__("decimal").Decimal("0.175"))
        self.assertEqual(decision.stop_risk_usdt, __import__("decimal").Decimal("0.35"))
        self.assertTrue(decision.capped)

    def test_fee_estimates_are_reserved_inside_trade_risk_budget(self):
        decision = RiskGovernor().approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            estimated_entry_fee_rate="0.0005",
            estimated_exit_fee_rate="0.0005",
        )
        self.assertTrue(decision.approved)
        self.assertGreater(decision.estimated_cost_usdt, 0)
        self.assertLess(decision.notional_usdt, __import__("decimal").Decimal("17.5"))
        self.assertLessEqual(
            decision.total_risk_usdt, decision.per_trade_budget_usdt
        )
        self.assertEqual(
            decision.total_risk_usdt,
            decision.stop_risk_usdt + decision.estimated_cost_usdt,
        )

    def test_portfolio_stop_risk_budget_reduces_new_position(self):
        governor = RiskGovernor()
        decision = governor.approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            open_positions=[OpenPositionRisk("ETHUSDT", "4.9")],
            requested_notional="100",
        )
        self.assertTrue(decision.approved)
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("5"))
        self.assertEqual(decision.stop_risk_usdt, __import__("decimal").Decimal("0.1"))
        self.assertEqual(decision.portfolio_remaining_risk_usdt, __import__("decimal").Decimal("0.10"))

    def test_leverage_cap_is_independent_of_stop_risk_cap(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        decision = RiskGovernor(config).approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="99",
            equity="100",
        )
        self.assertTrue(decision.approved)
        self.assertEqual(decision.notional_usdt, __import__("decimal").Decimal("300"))
        self.assertEqual(decision.leverage, __import__("decimal").Decimal("3"))

    def test_emergency_drawdown_latches_until_operator_reset(self):
        governor = RiskGovernor()
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        status = governor.update_equity("85", at=now)
        self.assertTrue(status.emergency_stop_latched)
        self.assertFalse(status.new_entries_allowed)

        with self.assertRaises(RuntimeError):
            governor.reset_emergency_stop(operator_approved=True)
        recovered = governor.update_equity("100", at=now)
        self.assertTrue(recovered.emergency_stop_latched)
        with self.assertRaises(PermissionError):
            governor.reset_emergency_stop()
        governor.reset_emergency_stop(operator_approved=True)
        self.assertFalse(governor.emergency_stop_latched)

    def test_daily_loss_pause_resets_on_new_utc_day_but_emergency_latch_does_not(self):
        config = RiskConfig(
            initial_balance="100",
            max_daily_loss_pct="0.10",
            emergency_drawdown_pct="0.90",
        )
        governor = RiskGovernor(config)
        day_one = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        paused = governor.update_equity("89", at=day_one)
        self.assertTrue(paused.daily_loss_paused)
        self.assertFalse(paused.emergency_stop_latched)

        next_day = datetime(2026, 12, 6, 0, 1, tzinfo=timezone.utc)
        reset = governor.update_equity("90", at=next_day)
        self.assertFalse(reset.daily_loss_paused)
        self.assertEqual(reset.daily_start_equity, __import__("decimal").Decimal("90"))

    def test_zero_count_caps_mean_unlimited_within_risk_budget(self):
        governor = RiskGovernor()
        decision = governor.approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
            daily_trade_count=500,
            same_symbol_open_count=500,
            correlated_open_count=500,
        )
        self.assertTrue(decision.approved)

    def test_nonzero_count_caps_are_enforced_when_configured(self):
        config = RiskConfig(
            max_daily_trades=10,
            max_same_symbol=2,
            correlation_limit=3,
        )
        governor = RiskGovernor(config)
        common = dict(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
        )
        self.assertEqual(
            governor.approve_entry(
                **common, daily_trade_count=10,
                same_symbol_open_count=0, correlated_open_count=0,
            ).reason,
            "DAILY_TRADE_COUNT_LIMIT",
        )
        self.assertEqual(
            governor.approve_entry(
                **common, daily_trade_count=0,
                same_symbol_open_count=2, correlated_open_count=0,
            ).reason,
            "SAME_SYMBOL_POSITION_LIMIT",
        )
        self.assertEqual(
            governor.approve_entry(
                **common, daily_trade_count=0,
                same_symbol_open_count=0, correlated_open_count=3,
            ).reason,
            "CORRELATION_POSITION_LIMIT",
        )

    def test_configured_count_cap_fails_closed_without_count_data(self):
        config = RiskConfig(max_daily_trades=10)
        decision = RiskGovernor(config).approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="98",
            equity="100",
        )
        self.assertFalse(decision.approved)
        self.assertEqual(decision.reason, "COUNT_DATA_UNAVAILABLE")

    def test_wrong_side_stop_is_rejected(self):
        decision = RiskGovernor().approve_entry(
            symbol="BTCUSDT",
            side="LONG",
            entry_price="100",
            stop_price="101",
            equity="100",
        )
        self.assertFalse(decision.approved)
        self.assertEqual(decision.reason, "STOP_ON_WRONG_SIDE")

    def test_risk_latch_and_equity_references_survive_state_restore(self):
        config = RiskConfig()
        original = RiskGovernor(config)
        original.update_equity(
            "85",
            at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        )
        state = original.state_dict()

        restored = RiskGovernor(config)
        restored.restore_state(state)
        status = restored.update_equity(
            "100",
            at=datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(status.emergency_stop_latched)
        self.assertEqual(status.peak_equity, __import__("decimal").Decimal("100"))
        self.assertEqual(status.current_equity, __import__("decimal").Decimal("100"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
