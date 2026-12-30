import json
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import short_strangle_rules as rules
from short_strangle_spot_check import (
    ChainQuote,
    Leg,
    decision,
    estimated_delta,
    implied_move_limits,
    nearest_delta,
    group_legs,
    is_strike_breach,
    is_volatility_spike,
    account_liquidity_in_currency,
    stock_hedge_for_adjustment,
)


def leg(right, strike, expiry="20991231", delta=None, iv=None):
    return Leg(SimpleNamespace(symbol="TEST", right=right, strike=strike,
                               lastTradeDateOrContractMonth=expiry), -1,
               delta=delta, implied_volatility=iv)


class ShortStrangleDecisionTests(unittest.TestCase):
    def test_call_spread_offset_triggers_tightening_instead_of_close(self):
        legs = {"P": leg("P", 90, delta=-.16), "C": leg("C", 110, delta=.52)}
        wing = leg("C", 115, delta=.47)
        wing.quantity = 1
        result = decision(legs, 111, .30, 1.25, .35, .45, wings=[wing])
        self.assertEqual(result.action, "REPOSITION")
        self.assertTrue(any("tighten only legs" in reason for reason in result.reasons))
        self.assertIn("C", result.replacement_rights)
        wing.contract.lastTradeDateOrContractMonth = "20991120"
        result = decision(legs, 111, .30, 1.25, .35, .45, wings=[wing])
        self.assertEqual(result.action, "TEMPORARY_CLOSE_REVIEW")

    def test_call_spread_roll_uses_quantities_and_inclusive_alert(self):
        expiry = (date.today() + timedelta(days=10)).strftime("%Y%m%d")
        legs = {"P": leg("P", 90, expiry, -.16), "C": leg("C", 110, expiry, .39)}
        legs["C"].quantity = -2
        wing = leg("C", 115, expiry, .301)
        wing.quantity = 2
        result = decision(legs, 100, .30, 1.25, .35, .45, wings=[wing])
        self.assertEqual(result.action, "HOLD")
        wing.delta = .265  # 2 x (0.39 - 0.265) = default 0.25 alert
        result = decision(legs, 100, .30, 1.25, .35, .45, wings=[wing])
        self.assertEqual(result.action, "ROLL")

    def test_hedge_liquidity_uses_account_and_quote_currency(self):
        ib = SimpleNamespace(
            accountSummary=lambda _: [
                SimpleNamespace(account="A", tag="ExcessLiquidity", currency="EUR", value="9000"),
                SimpleNamespace(account="B", tag="ExcessLiquidity", currency="USD", value="50000"),
            ],
            accountValues=lambda _: [
                SimpleNamespace(account="A", tag="ExchangeRate", currency="EUR", value="1"),
                SimpleNamespace(account="A", tag="ExchangeRate", currency="USD", value="0.9"),
            ],
        )
        self.assertEqual(account_liquidity_in_currency(ib, "A", "EUR"), 9000)
        self.assertEqual(account_liquidity_in_currency(ib, "A", "USD"), 10000)
        self.assertIsNone(account_liquidity_in_currency(ib, "A", "GBP"))

    def test_hold_when_deltas_are_safe(self):
        legs = {"P": leg("P", 90, delta=-0.20), "C": leg("C", 110, delta=0.20)}
        result = decision(legs, 100, 0.30, 1.25, 0.35, 0.45)
        self.assertEqual(result.action, "HOLD")

    def test_reposition_in_window(self):
        expiry = (date.today() + timedelta(days=34)).strftime("%Y%m%d")
        legs = {"P": leg("P", 90, delta=-0.40, expiry=expiry), "C": leg("C", 110, delta=0.20, expiry=expiry)}
        result = decision(legs, 100, 0.30, 1.25, 0.35, 0.45)
        self.assertEqual(result.action, "REPOSITION")

    def test_early_reposition_is_not_blocked_by_high_leg_or_combined_delta(self):
        expiry = (date.today() + timedelta(days=22)).strftime("%Y%m%d")
        legs = {"P": leg("P", 90, delta=-0.28, expiry=expiry), "C": leg("C", 110, delta=0.56, expiry=expiry)}
        result = decision(legs, 100, 0.30, 1.25, 0.25, 0.45)
        self.assertEqual(result.action, "REPOSITION")
        self.assertEqual(result.replacement_rights, ("P", "C"))

    def test_full_roll_starts_at_20_dte(self):
        expiry = (date.today() + timedelta(days=20)).strftime("%Y%m%d")
        legs = {"P": leg("P", 90, delta=-0.34, expiry=expiry), "C": leg("C", 110, delta=0.04, expiry=expiry)}
        result = decision(legs, 100, 0.30, 1.25, 0.25, 0.45)
        self.assertEqual(result.action, "ROLL")

    def test_low_delta_leg_can_be_tightened(self):
        expiry = (date.today() + timedelta(days=60)).strftime("%Y%m%d")
        legs = {"P": leg("P", 90, delta=-0.08, expiry=expiry), "C": leg("C", 110, delta=0.22, expiry=expiry)}
        result = decision(legs, 100, 0.30, 1.25, 0.35, 0.45)
        self.assertEqual(result.action, "REPOSITION")
        self.assertTrue(any("tighten only legs" in reason for reason in result.reasons))

    def test_hedge_uses_default_or_custom_spot_floor(self):
        expiry = (date.today() + timedelta(days=22)).strftime("%Y%m%d")
        legs = {
            "P": leg("P", 90, delta=-0.22, expiry=expiry),
            "C": leg("C", 610, delta=0.35, iv=0.30, expiry=expiry),
        }
        for option in legs.values():
            option.contract.multiplier = "100"
            option.mid_price = 5.0
        opens = {"C": ChainQuote(
            SimpleNamespace(right="C", strike=620, lastTradeDateOrContractMonth=expiry),
            0.25, None, None, bid=7, ask=9,
        )}
        args = SimpleNamespace(hedge_max_call_delta=0.35, vol_spike_ratio=1.25)
        self.addCleanup(rules.configure_ruleset, rules.RULESET_PATH)
        saved = rules.load_ruleset(rules.DEFAULT_RULESET_PATH)
        saved["parameters"].pop("hedge_min_spot")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "rules.json"
            path.write_text(json.dumps(saved), encoding="utf-8")
            self.assertEqual(rules.configure_ruleset(path)["parameters"]["hedge_min_spot"], 500)
            self.assertIsNone(stock_hedge_for_adjustment(legs, opens, None, 0.3, args, 9000))
            self.assertIsNone(stock_hedge_for_adjustment(legs, opens, 500, 0.3, args, 9000))
            self.assertEqual(stock_hedge_for_adjustment(legs, opens, 500.01, 0.3, args, 9000)[0], 13)

            saved["parameters"]["hedge_min_spot"] = 99.5
            path.write_text(json.dumps(saved), encoding="utf-8")
            rules.configure_ruleset(path)
            self.assertEqual(stock_hedge_for_adjustment(legs, opens, 100, 0.3, args, 9000)[0], 13)

            for invalid in (-1, True, None, "500"):
                saved["parameters"]["hedge_min_spot"] = invalid
                path.write_text(json.dumps(saved), encoding="utf-8")
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "hedge_min_spot"):
                    rules.load_ruleset(path)

    def test_hedge_requires_wide_opening_spreads_and_high_buyback_value(self):
        rules.configure_ruleset(rules.DEFAULT_RULESET_PATH)
        legs = {"P": leg("P", 450, delta=-0.22), "C": leg("C", 600, delta=0.35)}
        wing = leg("C", 625, delta=0.025)
        wing.quantity = 1
        for option, mid in ((legs["P"], 4), (legs["C"], 6), (wing, 1)):
            option.contract.multiplier = "100"
            option.mid_price = mid
        quote = ChainQuote(
            SimpleNamespace(right="C", strike=615, lastTradeDateOrContractMonth="20991231"),
            0.25, None, None, bid=7, ask=9,
        )
        args = SimpleNamespace(hedge_max_call_delta=0.35, vol_spike_ratio=1.25)
        hedge = stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, 8000, wings=(wing,))
        self.assertEqual(hedge[0], 10)
        self.assertIn("-0.50", hedge[1][-1])
        self.assertIsNone(stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, 9000, wings=(wing,)))
        self.assertIsNone(stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, None, wings=(wing,)))
        wing.delta = 0.03
        self.assertIsNone(stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, 8000, wings=(wing,)))
        wing.delta = 0.2
        self.assertIsNone(stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, 8000, wings=(wing,)))
        wing.delta = 0.025
        quote.bid = 7.01
        self.assertIsNone(stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, 8000, wings=(wing,)))
        quote.bid = None
        self.assertIsNone(stock_hedge_for_adjustment(legs, {"C": quote}, 550, 0.3, args, 8000, wings=(wing,)))

    def test_close_review_precedes_roll(self):
        expiry = (date.today() + timedelta(days=30)).strftime("%Y%m%d")
        legs = {"P": leg("P", 105, expiry=expiry, delta=-0.50, iv=0.60), "C": leg("C", 110, expiry=expiry, delta=0.20, iv=0.30)}
        result = decision(legs, 100, 0.30, 1.25, 0.35, 0.45)
        self.assertEqual(result.action, "TEMPORARY_CLOSE_REVIEW")
        self.assertTrue(result.reasons)

    def test_breach_and_volatility_helpers(self):
        put = leg("P", 100, delta=-0.4, iv=0.5)
        self.assertTrue(is_strike_breach(put, 99))
        self.assertTrue(is_volatility_spike([put], 0.3, 1.25))

    def test_outside_hours_delta_estimate_has_expected_sign(self):
        put = leg("P", 100, expiry="20991231")
        call = leg("C", 100, expiry="20991231")
        self.assertLess(estimated_delta(put.contract, 100, 0.50, 0.05), 0)
        self.assertGreater(estimated_delta(call.contract, 100, 0.50, 0.05), 0)

    def test_replacement_delta_never_exceeds_target(self):
        quotes = [
            SimpleNamespace(contract=SimpleNamespace(right="C", strike=1320), abs_delta=0.40),
            SimpleNamespace(contract=SimpleNamespace(right="C", strike=1400), abs_delta=0.24),
        ]
        selected = nearest_delta(quotes, "C", 0.25)
        self.assertEqual(selected.contract.strike, 1400)
        self.assertIsNone(nearest_delta(quotes[:1], "C", 0.25))

    def test_implied_move_limits_use_strangle_premium(self):
        self.assertEqual(implied_move_limits(100, 2.0, 3.0), (95.0, 105.0))

    def test_group_only_short_legs(self):
        positions = [
            SimpleNamespace(contract=SimpleNamespace(secType="OPT", symbol="TEST", right="P", strike=90, lastTradeDateOrContractMonth="20991231"), position=-1),
            SimpleNamespace(contract=SimpleNamespace(secType="OPT", symbol="TEST", right="C", strike=110, lastTradeDateOrContractMonth="20991231"), position=-1),
            SimpleNamespace(contract=SimpleNamespace(secType="OPT", symbol="TEST", right="C", strike=120, lastTradeDateOrContractMonth="20991231"), position=1),
        ]
        groups = group_legs(positions)
        self.assertEqual(set(groups[('TEST', '20991231')]), {'P', 'C'})
        self.assertEqual(groups[('TEST', '20991231')]['P'].quantity, -1)


if __name__ == "__main__":
    unittest.main()
