import argparse
import asyncio
import json
import os
import re
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import short_strangle_service as service


class DashboardTemplateTests(unittest.TestCase):
    def setUp(self):
        self.app = service.create_app(SimpleNamespace(ruleset=service.check.shared_rules.DEFAULT_RULESET_PATH))
        self.addCleanup(self.app.extensions["stop_portfolio_worker"])
        self.client = self.app.test_client()

    def test_pages_load_external_assets_and_shared_overlay(self):
        for path in ("/", "/backtest"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertEqual(html.count('id="panel-overlay"'), 1)
                self.assertNotIn("<style>", html)
                self.assertNotIn("<script>", html)
                if path == "/backtest":
                    self.assertEqual(response.headers["Content-Security-Policy"], "frame-ancestors 'self'")
                assets = re.findall(r'(?:src|href)="(/[^"]+)"', html)
                self.assertIn("/static/shared.css", assets)
                self.assertIn("/static/panel-overlay.js", assets)
                for url in assets:
                    with self.client.get(url) as asset:
                        self.assertEqual(asset.status_code, 200, url)
                        self.assertTrue(asset.cache_control.no_store, url)
                        self.assertNotEqual(asset.mimetype, "text/html", url)

    def test_html_edits_are_visible_without_restarting(self):
        with TemporaryDirectory() as folder:
            self.app.template_folder = folder
            page = Path(folder) / "panopticon.html"
            page.write_text("Original", encoding="utf-8")
            self.assertEqual(self.client.get("/").text, "Original")
            page.write_text("Updated", encoding="utf-8")
            # Force distinct timestamps even on filesystems with coarse resolution.
            modified = page.stat().st_mtime + 2
            os.utime(page, (modified, modified))
            self.assertEqual(self.client.get("/").text, "Updated")


class MultiLegTests(unittest.TestCase):
    def position(self, side, strike, quantity, expiry="20270319"):
        contract = service.check.Option("FRHC", expiry, strike, side, "SMART", currency="USD",
                                        multiplier="100", conId=strike)
        return SimpleNamespace(account="Account", contract=contract, position=quantity, avgCost=100)

    def setUp(self):
        self.shorts = [self.position("P", 150, -1), self.position("C", 185, -1)]
        self.longs = [self.position("C", 210, 1)]
        self.greeks = {150: (-0.300, -0.020), 185: (0.412, -0.018), 210: (0.232, -0.045),
                       130: (-0.10, -0.012)}

    def test_current_and_proposed_include_jade_lizard_and_iron_condor_longs(self):
        for longs, name, delta, theta in [
            (self.longs, "Jade lizard", 0.120, -0.007),
            (self.longs + [self.position("P", 130, 1)], "Iron condor", 0.020, -0.019),
        ]:
            pairs = list(service.option_pairs(self.shorts))
            legs = pairs[0][2]
            wings = service.match_wings(pairs, longs)[0]
            for leg in (*legs.values(), *wings):
                leg.delta, leg.theta = self.greeks[leg.strike]
            replacement = service.DashboardChainQuote(self.position("C", 195, -1).contract, .212, -.01, .4)
            review = service.GroupReview(180, .4, "REPOSITION", [], 0, 0, {"C": replacement}, {}, wings)
            result = service.review_details("Account", "FRHC", legs, review, .05)
            current, proposed = result["current"], result["proposed"]
            self.assertEqual(current["strategy"], name)
            self.assertAlmostEqual(current["callSpread"]["delta"], -.180)
            self.assertAlmostEqual(proposed["callSpread"]["delta"], .020)
            self.assertEqual(len(current["longLegs"]), len(longs))
            self.assertAlmostEqual(current["netDelta"], delta * 100)
            self.assertAlmostEqual(current["thetaSum"], theta)
            self.assertAlmostEqual(proposed["comboDelta"], delta + .2)
            self.assertAlmostEqual(proposed["thetaSum"], theta - .008)
            self.assertTrue(all(leg["change"] == "Keep" for leg in proposed["longLegs"]))

    def test_jade_lizard_net_greeks_and_retained_wing_after_roll(self):
        pairs = list(service.option_pairs(self.shorts))
        legs = pairs[0][2]
        wing, = service.match_wings(pairs, self.longs)[0]
        legs["P"].delta, legs["P"].theta = -.298, -.207
        call = legs["C"]
        call.delta, call.theta, call.gamma, call.vega = .445, -.045, .0104, .2932
        wing.delta, wing.theta, wing.gamma, wing.vega = .325, -.0957, .0093, .3172
        replacement = service.DashboardChainQuote(self.position("C", 195, -1, "20270416").contract, .21, -.01, .4)
        review = service.GroupReview(185, .4, "ROLL", [], 0, 0, {"C": replacement}, {}, [wing])
        result = service.review_details("Account", "FRHC", legs, review, .05)
        current = result["current"]
        self.assertEqual(current["callSpread"], dict(delta=-.120, theta=-.0507, gamma=-.0011,
                                                     vega=.024, deltaEstimated=False, thetaEstimated=False))
        self.assertAlmostEqual(current["comboDelta"], .178)
        self.assertAlmostEqual(current["thetaSum"], .1563)
        self.assertEqual(current["legs"][1]["delta"], -.445)
        self.assertEqual(current["longLegs"][0]["delta"], .325)
        self.assertIsNone(result["proposed"]["callSpread"])
        self.assertAlmostEqual(result["proposed"]["comboDelta"], .298 - .21 + .325)

    def test_extra_contracts_and_other_expiries_count_once_across_pairs(self):
        pairs = list(service.option_pairs(self.shorts + [self.position("P", 140, -1),
                                                         self.position("C", 200, -1)]))
        wings = service.match_wings(pairs, [self.position("C", 210, 3), self.position("P", 145, 1, "20270416")])
        self.assertEqual(sum(leg.quantity for group in wings.values() for leg in group), 4)
        self.assertEqual([(leg.strike, leg.quantity) for leg in wings[1]], [(210, 2)])

    def test_spot_check_quotes_long_call_and_reports_signed_totals_on_hold(self):
        check = service.check
        ib = MagicMock()
        ib.positions.return_value = self.shorts + self.longs
        args = SimpleNamespace(symbol="FRHC", exchange="SMART", wait=1, risk_free_rate=.05,
                               vol_spike_ratio=1.5, threat_delta=.55, close_delta=.62)

        def quote(ib, contract, wait, exchange):
            delta, theta = self.greeks[contract.strike]
            return SimpleNamespace(delta=delta, theta=theta), 2, 2

        with (patch.object(check, "parse_args", return_value=args), patch.object(check, "print_rules"),
              patch.object(check, "connect", return_value=ib), patch.object(check, "request_model", side_effect=quote),
              patch.object(check, "request_underlying", return_value=(180, .4)),
              patch.object(check, "decision", return_value=check.shared_rules.RuleDecision("HOLD", ())),
              patch.object(check, "print_block") as output):
            self.assertEqual(check.main(), 0)
        lines = output.call_args_list[0].args[1]
        self.assertIn("Position: Jade lizard", lines)
        self.assertIn("Net call: delta -0.1800, theta -0.0270, gamma n/a, vega n/a", lines)
        self.assertTrue(any("Long C: strike 210" in line for line in lines))
        self.assertIn("Current position delta sum: +0.120", lines)
        self.assertIn("Current theta sum/day: -0.0070", lines)


class ProposalQuoteTests(unittest.TestCase):
    def setUp(self):
        service.check.activate_ruleset(service.check.shared_rules.DEFAULT_RULESET_PATH)
        self.clock = self.enterContext(patch.object(service, "date", wraps=date))
        self.enterContext(patch.object(service.check, "date", self.clock))
        self.clock.today.return_value = date(2026, 12, 29)
        self.args = SimpleNamespace(vol_spike_ratio=1.25, threat_delta=0.35, close_delta=0.45,
                                    hedge_max_call_delta=0.35, target_delta=0.20)
        self.legs = {
            right: service.DashboardLeg(
                service.check.Option("TEST", "20270115", strike, right, "SMART", currency="USD"),
                -1, delta=delta, bid=1.9, ask=2.1, mid_price=2,
            )
            for right, strike, delta in (("P", 160, -0.25), ("C", 200, 0.38))
        }

    def quote(self, right, strike, delta, bid, ask, expiry="20270219"):
        contract = service.check.Option("TEST", expiry, strike, right, "SMART", currency="USD")
        return service.DashboardChainQuote(
            contract, delta, -0.08, 0.8, bid=bid, ask=ask, quote_price=3.72,
            mid_price=service.check.bid_ask_mid(SimpleNamespace(bid=bid, ask=ask)),
        )

    def propose(self, calls, *, stock=(), refine=None, reposition=False):
        rule = (service.check.shared_rules.RuleDecision("REPOSITION", (), ("C",)) if reposition else
                service.check.shared_rules.RuleDecision("ROLL", ("roll both legs",), ("P", "C")))
        chain = {"P": [self.quote("P", 150, -0.18, 3.9, 4.1)], "C": calls}
        with patch.object(service.check, "decision", return_value=rule):
            return service.propose_trade(
                self.legs, 184, 0.3, self.args, stock, lambda *_: "20270219",
                lambda right, *_: chain[right], refine,
            )

    def test_below_alert_hold_has_only_a_reason_and_skips_hedge_lookup(self):
        self.clock.today.return_value = date(2026, 12, 30)
        self.legs["P"].delta, self.legs["C"].delta = -.136, .307
        self.args.threat_delta = .45
        for leg in self.legs.values():
            leg.contract.lastTradeDateOrContractMonth = "20270219"
        quotes = MagicMock()
        with patch.multiple(service.check.shared_rules, ALERT_DELTA=.39, LONG_REPOSITION_MIN_DTE=49,
                            LOW_DELTA_TRIGGER=.04):
            review = service.propose_trade(self.legs, 245, .5, self.args, (), None, quotes)
            self.legs["C"].delta = .39
            alerted = service.propose_trade(self.legs, 245, .5, self.args, (), None, None)
        self.assertEqual(review.action, "HOLD")
        self.assertIn("below the 0.39 alert threshold", review.reasons[0])
        self.assertFalse(review.hold_checks)
        self.assertFalse(review.hold_hedges)
        quotes.assert_not_called()
        self.assertTrue(alerted.hold_checks)
        self.assertIn("shares", alerted.hold_hedges)

    def test_frhc_call_spread_alert_is_independent_of_put(self):
        rules = service.check.shared_rules
        self.addCleanup(service.check.activate_ruleset, rules.DEFAULT_RULESET_PATH)
        service.check.activate_ruleset(rules.DEFAULT_RULESET_PATH.with_name("frhc_1d_best_rules.json"))
        self.clock.today.return_value = date(2026, 12, 30)
        self.args.threat_delta, self.args.close_delta = .55, .62
        for leg in self.legs.values():
            leg.contract.lastTradeDateOrContractMonth = "20270319"
        put, call = self.legs["P"], self.legs["C"]
        put.delta, call.delta = -.306, .418
        wing = service.DashboardLeg(self.quote("C", 210, .305, 3, 4, "20270319").contract, 1, delta=.305)
        quotes = MagicMock(return_value=[])

        def review():
            return service.propose_trade(self.legs, 182.78, 1.163, self.args, (), None, quotes, wings=[wing])

        result = review()
        self.assertEqual(result.action, "HOLD")
        self.assertIn("shares", result.hold_hedges)
        self.assertIn("Put |Δ| 0.306 reached its 0.190", result.reasons[0])
        self.assertIn("Net call Δ -0.113 is below the 0.190", result.reasons[-1])
        details = service.review_details("Account", "TEST", self.legs, result, .05)
        self.assertEqual(details["current"]["callSpread"]["delta"], -.113)
        self.assertEqual(details["reasonAlerts"], [True, False])

        quotes.reset_mock()
        put.delta = -.15
        self.assertFalse(review().hold_hedges)
        quotes.assert_not_called()
        wing.delta = .238
        self.assertFalse(review().hold_hedges)
        wing.delta = .228
        call_alert = review()
        self.assertIn("shares", call_alert.hold_hedges)
        self.assertEqual(service.review_details("Account", "TEST", self.legs, call_alert, .05)["reasonAlerts"],
                         [False, True])
        self.clock.today.return_value = date(2027, 1, 31)  # 47 DTE
        self.assertEqual(review().action, "NO_TRADE")  # Empty replacement chain
        quotes.assert_called_with("C", "20270319", 182.78)
        wing.delta = .305
        self.assertEqual(review().action, "HOLD")
        put.delta = -.306
        # The untested net call is below the 0.14 keep floor, so both sides change.
        quotes.reset_mock()
        self.assertEqual(review().action, "NO_TRADE")
        self.assertEqual([c.args[0] for c in quotes.call_args_list], ["P", "C"])

    def test_reposition_targets_net_call_delta_and_preserves_vertical(self):
        self.legs["P"].delta = -.21
        self.legs["C"].delta = .42
        for leg in self.legs.values():
            leg.contract.lastTradeDateOrContractMonth = "20270319"
        wing = service.DashboardLeg(self.quote("C", 210, .37, 3, 4, "20270319").contract, 1, delta=.37)
        chain = [self.quote("C", strike, delta, 3, 4, "20270319")
                 for strike, delta in [(180, .64), (185, .61), (200, .42), (210, .37), (220, .20)]]
        result = service.propose_trade(self.legs, 182, .5, self.args, (), None, lambda *_: chain, wings=[wing])
        self.assertEqual(result.action, "REPOSITION")
        self.assertEqual(result.replacements["C"].contract.strike, 185)
        details = service.review_details("Account", "TEST", self.legs, result, .05)
        self.assertEqual(details["proposed"]["callSpread"]["delta"], -.24)

    def test_hold_shows_independent_share_and_option_hedges_below_min_spot(self):
        self.legs["P"].delta = -.306
        self.legs["C"].delta = .416
        quotes = MagicMock(return_value=[
            self.quote("C", 205, .11, 0, 2.50, "20270115"),
            self.quote("C", 210, .12, 2.05, 2.35, "20270115"),
            self.quote("C", 215, .08, 1.50, 1.90, "20270115"),
            self.quote("C", 220, .11, 1.10, 1.20),
        ])
        rule = service.check.shared_rules.RuleDecision("HOLD", (), hold_alert=True)
        with patch.object(service.check, "decision", return_value=rule):
            review = service.propose_trade(self.legs, 178, .5, self.args, (), None, quotes)
        quotes.assert_called_once_with("C", "20270115", 178)
        result = service.review_details("Account", "TEST", self.legs, review, .05)
        self.assertEqual(result["action"], "HOLD")
        self.assertIsNone(result["proposed"])
        self.assertEqual(result["tradeShares"], 0)
        alternatives = result["holdHedges"]
        self.assertEqual(alternatives["shares"]["quantity"], 11)
        self.assertAlmostEqual(alternatives["shares"]["after"], 0)
        option = alternatives["option"]
        self.assertEqual(option["strike"], 210)
        self.assertAlmostEqual(option["after"], 1)
        self.assertAlmostEqual(option["mid"], 2.20)
        self.assertAlmostEqual(option["bidDebit"], 205)

    def test_long_call_reverses_the_hold_hedge_direction(self):
        self.legs["P"].delta = -.307
        self.legs["C"].delta = .411
        wing = service.DashboardLeg(self.quote("C", 210, .303, 3, 3.5).contract, 1, delta=.303)
        alternatives = service.hold_hedges(self.legs, [wing], 182.49, lambda *_: [])
        self.assertEqual(alternatives["shares"]["quantity"], -20)

    def test_hold_uses_long_legs_and_rejects_overhedging(self):
        wing = service.DashboardLeg(self.legs["C"].contract, 1, delta=.23)
        quotes = MagicMock(return_value=[self.quote("P", 150, -.25, 2, 2.5, "20270115")])
        choices = service.hold_hedges(self.legs, [wing], 184, quotes)
        quotes.assert_called_once_with("P", "20270115", 184)
        self.assertEqual(choices["shares"]["quantity"], -10)
        self.assertNotIn("option", choices)
        quotes.return_value = [self.quote("P", 150, -.10, 2, 2.5, "20270115")]
        self.assertEqual(service.hold_hedges(self.legs, [wing], 184, quotes)["option"]["right"], "P")
        wing.delta = .13
        self.assertFalse(service.hold_hedges(self.legs, [wing], 184, quotes))
        wing.delta = None
        self.assertFalse(service.hold_hedges(self.legs, [wing], 184, quotes))

    def test_hold_explains_the_active_rules_even_after_switching_symbols(self):
        self.args.threat_delta = 0.55
        self.args.close_delta = 0.62
        self.args.vol_spike_ratio = 1.66
        for right, strike, delta in (("P", 150, -0.380), ("C", 185, 0.349)):
            leg = self.legs[right]
            leg.contract.lastTradeDateOrContractMonth = "20270319"
            leg.contract.strike = strike
            leg.delta = delta
        with patch.multiple(service.check.shared_rules, ALERT_DELTA=0.19, ROLL_DTE=34,
                            EARLY_REPOSITION_MIN_DTE=47, EARLY_REPOSITION_MAX_DTE=47,
                            LONG_REPOSITION_MIN_DTE=58, LOW_DELTA_TRIGGER=0.08):
            review = service.propose_trade(self.legs, 178.24, 1.173, self.args, (), None, None)
        details = service.review_details("Account", "FRHC", self.legs, review, 0.05)
        self.assertEqual(details["action"], "HOLD")
        checks = {row["rule"]: {c["text"]: c["met"] for c in row["conditions"]}
                  for row in details["holdChecks"]}
        self.assertEqual(checks["Reposition"], {"DTE > 58": True, "Highest |Δ| ≥ 0.550": False})
        self.assertEqual(checks["Early reposition"], {"47 DTE": False, "Alert at |Δ| ≥ 0.190": True})
        self.assertFalse(checks["Roll both legs"]["DTE ≤ 34"])
        self.assertTrue(all(not all(row.values()) for row in checks.values()))

    def test_mixed_expiries_cannot_force_a_roll_past_60_dte(self):
        self.legs["P"].contract.lastTradeDateOrContractMonth = "20270319"
        self.legs["P"].delta = -0.366
        self.legs["C"].delta = 0.091
        later_expiry = MagicMock(return_value="20270617")
        quotes = MagicMock()
        review = service.propose_trade(self.legs, 181.58, 1.173, self.args, [SimpleNamespace(position=10)],
                                       later_expiry, quotes)
        details = service.review_details("Account", "TEST", self.legs, review, 0.05)
        self.assertEqual(details["action"], "NO_TRADE")
        self.assertIsNone(details["proposed"])
        self.assertEqual(details["tradeShares"], 0)
        self.assertIn("60 DTE", details["reasons"][0])
        self.assertIn("2027-02-27", details["reasons"][0])
        later_expiry.assert_not_called()
        quotes.assert_not_called()

    def test_roll_allows_60_dte_but_rejects_61_before_quoting(self):
        self.clock.today.return_value = date(2026, 12, 21)
        call = self.quote("C", 230, 0.185, 3.6, 3.8)
        review = self.propose([call])
        self.assertEqual(review.action, "ROLL")
        self.assertEqual(set(review.replacements), {"P", "C"})

        self.clock.today.return_value = date(2026, 12, 20)
        quotes = MagicMock()
        rule = service.check.shared_rules.RuleDecision("ROLL", (), ("P", "C"))
        with patch.object(service.check, "decision", return_value=rule):
            review = service.propose_trade(self.legs, 184, 0.3, self.args, (), lambda *_: "20270219", quotes)
        self.assertEqual(review.action, "NO_TRADE")
        self.assertIn("60 DTE", review.reasons[0])
        quotes.assert_not_called()

    def test_roll_ignores_contracts_outside_the_requested_expiry(self):
        call = self.quote("C", 230, 0.185, 3.6, 3.8, expiry="20270617")
        review = self.propose([call])
        self.assertEqual(review.action, "NO_TRADE")
        self.assertIn("C", review.replacement_issues)

    def test_missing_february_call_bid_blocks_entire_roll_even_with_fallback_premium(self):
        call = self.quote("C", 230, 0.185, None, 4)
        stock = [SimpleNamespace(position=10)]
        review = self.propose([call], stock=stock)
        details = service.review_details("Account", "TEST", self.legs, review, 0.05)
        self.assertIsNone(details["proposed"])
        self.assertEqual(details["action"], "NO_TRADE")
        self.assertFalse(details["holdHedges"])
        self.assertIn("roll both legs", details["reasons"])
        self.assertIn("2027-02-19 strike 230", details["issues"]["C"])
        self.assertIn("bid/ask", details["issues"]["C"])
        self.assertFalse(details["replacementNeeded"])
        self.assertIsNone(details["cashFlow"])
        self.assertEqual(details["tradeShares"], 0)
        self.assertEqual(details["current"]["shares"], 10)
        ib = MagicMock()
        service.preview_initial_margin(ib, "Account", "TEST", "USD", self.legs, review, stock, self.args)
        ib.run.assert_not_called()

    def test_invalid_quotes_cannot_be_recommended(self):
        for bid, ask in [(0, 4), (-1, 4), (3, None), (3, 2), (float("nan"), 4),
                         (3, float("inf"))]:
            with self.subTest(bid=bid, ask=ask):
                review = self.propose([self.quote("C", 230, 0.185, bid, ask)])
                self.assertEqual(review.action, "NO_TRADE")
                self.assertIn("C", review.replacement_issues)

    def test_wide_spreads_warn_without_displacing_the_closest_delta(self):
        self.legs["C"].bid, self.legs["C"].ask = 1, 3
        wide = self.quote("C", 230, 0.195, 1, 7)
        narrow = self.quote("C", 235, 0.19, 3.9, 4.1)
        review = self.propose([wide, narrow])
        self.assertIs(review.replacements["C"], wide)
        details = service.review_details("Account", "TEST", self.legs, review, 0.05)
        self.assertEqual(details["action"], "ROLL")
        self.assertIsNotNone(details["proposed"])
        self.assertEqual(details["cashFlow"], 400)
        self.assertEqual(details["wideSpreads"], [
            {"side": "Close", "right": "C", "strike": 200, "spread": 1.0},
            {"side": "Open", "right": "C", "strike": 230, "spread": 1.5},
        ])

    def test_exactly_fifty_percent_has_no_warning_after_delta_refinement(self):
        no_bid = self.quote("C", 230, 0.195, 0, 1.26)
        estimated = self.quote("C", 235, 0.19, 1, 1.05)
        estimated.delta_estimated = True
        boundary = self.quote("C", 240, 0.18, 0.75, 1.25)

        def refine(quote, spot):
            if quote is estimated:
                quote.delta = 0.21

        review = self.propose([no_bid, estimated, boundary], refine=refine)
        self.assertEqual(review.action, "ROLL")
        self.assertIs(review.replacements["C"], boundary)
        details = service.review_details("Account", "TEST", self.legs, review, 0.05)
        self.assertEqual(details["cashFlow"], 100)
        self.assertEqual(details["wideSpreads"], [])

    def test_only_changed_legs_need_two_sided_quotes(self):
        self.legs["P"].bid = None
        call = self.quote("C", 230, 0.185, 3.6, 3.8, expiry="20270115")
        self.assertEqual(self.propose([call], reposition=True).action, "REPOSITION")
        self.legs["C"].bid = 0
        review = self.propose([call], reposition=True)
        self.assertEqual(review.action, "NO_TRADE")
        self.assertIn("current strike 200", review.replacement_issues["C"])


class ComboSnapshotTests(unittest.TestCase):
    def test_rolled_pair_must_be_unique_in_the_same_account_symbol_and_currency(self):
        def key(strike, account="Account", symbol="QLYS", currency="USD"):
            return json.dumps([account, symbol, currency, [1, "P", "2027-01-15", strike],
                               [2, "C", "2027-01-15", 270]])

        old, new, other = key(210), key(200), key(190)
        unrelated = [key(200, account="Other"), key(200, symbol="TEST"), key(200, currency="EUR")]
        self.assertEqual(service.resolve_combo(old, [new, old], set()), old)
        self.assertIsNone(service.resolve_combo(old, unrelated, set()))
        self.assertIsNone(service.resolve_combo(old, [new, other], set()))
        self.assertIsNone(service.resolve_combo(old, [other], {other}))
        self.assertEqual(service.resolve_combo(old, [new, other, *unrelated], {other}), new)

    def ruleset_directory(self, entries):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        template = service.check.shared_rules.load_ruleset(service.DATA_DIR / "short_strangle_rules.json")
        for filename, label, delta in entries:
            ruleset = {**template, "name": label, "parameters": {**template["parameters"], "replacement_delta": delta}}
            (root / filename).write_text(json.dumps(ruleset), encoding="utf-8")
        return root

    def test_expensive_open_can_be_deferred_with_a_delta_reducing_stock_hedge(self):
        expiry = "20270115"

        def option(right, strike):
            return service.check.Option("TEST", expiry, strike, right, "SMART", multiplier="100", currency="USD")

        legs = {
            "P": service.DashboardLeg(option("P", 450), -1, delta=-0.22, mid_price=4),
            "C": service.DashboardLeg(option("C", 600), -1, delta=0.35, mid_price=6),
        }
        wing = service.DashboardLeg(option("C", 625), 1, delta=0.025, mid_price=1)
        replacement = service.DashboardChainQuote(option("C", 615), 0.25, None, None, bid=7, ask=9)
        args = SimpleNamespace(vol_spike_ratio=1.25, threat_delta=0.35, close_delta=0.45,
                               hedge_max_call_delta=0.35, target_delta=0.25)
        rule = service.check.shared_rules.RuleDecision("REPOSITION", (), ("C",))
        service.check.activate_ruleset(service.check.shared_rules.DEFAULT_RULESET_PATH)
        with patch.object(service.check, "decision", return_value=rule):
            result = service.propose_trade(
                legs, 550, 0.3, args, (), lambda *_: None, lambda *_: [replacement],
                wings=(wing,), excess_liquidity=8000,
            )
        details = service.review_details("Account", "TEST", legs, result, 0.05)
        self.assertEqual(details["action"], "HEDGE")
        self.assertEqual(details["tradeShares"], 10)
        self.assertAlmostEqual(details["current"]["netDelta"], -10.5)
        self.assertAlmostEqual(details["proposed"]["netDelta"], -0.5)

    def test_initial_margin_preview_sends_whole_option_change_as_one_what_if(self):
        expiry = (date.today() + timedelta(days=45)).strftime("%Y%m%d")
        old = service.check.Option("TEST", expiry, 90, "P", "SMART", conId=1, currency="USD")
        new = service.check.Option("TEST", expiry, 85, "P", "SMART", conId=2, currency="USD")
        kept = service.check.Option("TEST", expiry, 110, "C", "SMART", conId=3, currency="USD")
        legs = {"P": service.DashboardLeg(old, -3), "C": service.DashboardLeg(kept, -2)}
        replacement = service.DashboardChainQuote(new, -0.2, -0.3, 0.25)
        review = service.GroupReview(100, 0.25, "REPOSITION", [], 0, 0, {"P": replacement}, {})
        ib = MagicMock()
        ib.RaiseRequestErrors = False
        ib.reqContractDetailsAsync = AsyncMock(side_effect=lambda contract: [
            SimpleNamespace(contract=contract, validExchanges="SMART,CBOE")
        ])
        ib.whatIfOrderAsync = AsyncMock(return_value=SimpleNamespace(initMarginChange="-275.00"))
        args = SimpleNamespace(exchange="SMART")

        with asyncio.Runner() as runner:
            ib.run.side_effect = runner.run
            service.preview_initial_margin(ib, "Account", "TEST", "USD", legs, review, [], args)
        ib.whatIfOrderAsync.assert_awaited_once()
        contract, order = ib.whatIfOrderAsync.await_args.args
        self.assertEqual((contract.secType, contract.exchange), ("BAG", "CBOE"))
        self.assertEqual([(leg.conId, leg.action, leg.ratio) for leg in contract.comboLegs],
                         [(1, "BUY", 1), (2, "SELL", 1)])
        self.assertEqual((order.account, order.action, order.totalQuantity), ("Account", "BUY", 3))
        self.assertEqual(order.tif, "DAY")
        self.assertTrue(order.whatIf)
        self.assertFalse(ib.RaiseRequestErrors)
        self.assertEqual(service.review_details("Account", "TEST", legs, review, 0.05)["initMarginChange"], -275.0)

    def test_combo_theta_uses_signed_quantities_and_keeps_wings_in_proposed_position(self):
        expiry = (date.today() + timedelta(days=45)).strftime("%Y%m%d")

        def option(right, strike):
            return service.check.Option("TEST", expiry, strike, right, "SMART", multiplier="100", currency="USD")

        legs = {
            "P": service.DashboardLeg(option("P", 90), -2, theta=-0.4),
            "C": service.DashboardLeg(option("C", 110), -3, theta=-0.6),
        }
        wing = service.DashboardLeg(option("P", 80), 2, theta=-0.1)
        replacement = service.DashboardChainQuote(option("C", 115), 0.2, -0.3, 0.25)
        review = service.GroupReview(100, 0.25, "REPOSITION", [], 0, 0, {"C": replacement}, {}, wings=[wing])

        result = service.review_details("Account", "TEST", legs, review, 0.05)
        self.assertAlmostEqual(result["current"]["thetaSum"], 2.4)
        self.assertAlmostEqual(result["proposed"]["thetaSum"], 1.5)

        wing.theta = None
        result = service.review_details("Account", "TEST", legs, review, 0.05)
        self.assertIsNone(result["current"]["thetaSum"])
        self.assertIsNone(result["proposed"]["thetaSum"])

    def test_ruleset_selection_and_reload_are_scoped_to_the_combo(self):
        expiry = (date.today() + timedelta(days=45)).strftime("%Y%m%d")
        positions = []
        for con_id, (right, strike, quantity) in enumerate(
            [("P", 80, -1), ("P", 90, -1), ("C", 110, -1), ("C", 120, -1), ("P", 70, 1)], start=1
        ):
            contract = service.check.Option("TEST", expiry, strike, right, "SMART",
                                            conId=con_id, multiplier="100", currency="USD")
            positions.append(SimpleNamespace(account="Account", contract=contract, position=quantity, avgCost=100))

        def review(ib, symbol, legs, args, stock_positions, *, account, wings, progress, cache):
            for leg in legs.values():
                leg.mid_price = 1
                leg.theta = -0.4
            for wing in wings:
                wing.mid_price = 0.5
                wing.theta = -0.15
            return service.GroupReview(100, 0.25, "HOLD", [], 0, 0, {}, {}, wings=list(wings))

        default = "short_strangle_rules.json"
        alternate = "short_strangle_rules_mpwr.json"
        data_dir = self.ruleset_directory([(default, "Default Short Strangle", 0.20), (alternate, "MPWR Short Strangle", 0.25)])
        parser = argparse.ArgumentParser()
        service.add_spot_check_arguments(parser, data_dir / default)
        args = parser.parse_args([])
        args.account = None
        args.demo = False
        ib = MagicMock()
        ib.isConnected.return_value = True
        ib.reqPositions.return_value = positions
        ib.accountSummary.return_value = [
            SimpleNamespace(account="Account", tag="ExcessLiquidity", value="12500.50", currency="EUR"),
            SimpleNamespace(account="Account", tag="AvailableFunds", value="5000.00", currency="EUR"),
        ]

        with (
            patch.object(service, "DATA_DIR", data_dir),
            patch.object(service.check, "IB", return_value=ib),
            patch.object(service.check, "activate_ruleset", side_effect=service.check.shared_rules.load_ruleset),
            patch.object(service, "review_group", side_effect=review) as review_group,
            patch.object(service, "PORTFOLIO_WAIT", 1),
        ):
            app = service.create_app(args)
            self.addCleanup(app.extensions["stop_portfolio_worker"])
            client = app.test_client()

            def request(action, ruleset, combo=None, others=()):
                response = client.post("/api/portfolio", headers={"X-Dashboard-Refresh": "1"},
                                       json={"action": action, "ruleset": ruleset, "comboKey": combo,
                                             "otherComboKeys": others})
                self.assertEqual(response.status_code, 200)
                state = response.get_json()
                for _ in range(3):
                    if state["status"] != "loading":
                        break
                    state = client.get("/api/portfolio", query_string={"after": state["revision"]}).get_json()
                self.assertEqual(state["status"], "ready", state["message"])
                self.assertEqual(state["comboKey"], combo)
                return state

            roster = request("refresh", default)
            self.assertEqual(roster["excessLiquidity"],
                             [{"account": "Account", "value": 12500.50, "currency": "EUR"}])
            first_group, second_group = roster["snapshot"]["reviews"]
            first, second = first_group["comboKey"], second_group["comboKey"]
            self.assertAlmostEqual(first_group["current"]["thetaSum"], 0.65)
            self.assertAlmostEqual(second_group["current"]["thetaSum"], 0.8)
            self.assertEqual(review_group.call_count, 2)

            first_snapshot = request("select", alternate, first)
            second_snapshot = request("select", alternate, second)
            for combo, state in [(first, first_snapshot), (second, second_snapshot)]:
                self.assertFalse(state["cached"])
                self.assertEqual([group["comboKey"] for group in state["snapshot"]["reviews"]], [combo])
            self.assertEqual(review_group.call_count, 4)

            refreshed = request("reload", alternate, first)
            self.assertFalse(refreshed["cached"])
            self.assertNotEqual(refreshed["updatedAt"], first_snapshot["updatedAt"])
            second_cached = request("select", alternate, second)
            self.assertTrue(second_cached["cached"])
            self.assertEqual(second_cached["updatedAt"], second_snapshot["updatedAt"])
            self.assertEqual(second_cached["snapshot"], second_snapshot["snapshot"])
            self.assertEqual(request("select", alternate, first)["updatedAt"], refreshed["updatedAt"])
            self.assertTrue(request("select", default, first)["cached"])
            self.assertEqual(review_group.call_count, 5)

            # The first pair rolled while the dashboard was open. The other panel stays put.
            for index, strike in [(0, 75), (2, 105)]:
                contract = positions[index].contract
                contract.conId += 100
                contract.strike = strike
                contract.lastTradeDateOrContractMonth = "20270319"

            def repriced(ib, symbol, legs, args, stock, **kwargs):
                self.assertEqual(args.target_delta, 0.25)
                replacement = service.DashboardChainQuote(
                    service.check.Option(symbol, "20270319", 115, "C", "SMART", currency="USD"),
                    0.24, -0.1, 0.3, mid_price=2)
                return service.GroupReview(102, 0.3, "REPOSITION", [], 0, 0, {"C": replacement}, {})

            review_group.side_effect = repriced
            with patch.object(service, "preview_initial_margin"):
                rolled = request("reload", alternate, first, [second])
            group, = rolled["snapshot"]["reviews"]
            self.assertFalse(rolled["cached"])
            self.assertNotEqual(group["comboKey"], first)
            self.assertEqual(group["spot"], 102)
            self.assertEqual([leg["strike"] for leg in group["current"]["legs"]], [75, 105])
            self.assertEqual([leg["strike"] for leg in group["proposed"]["legs"]], [75, 115])
            self.assertTrue(request("select", alternate, group["comboKey"])["cached"])
            self.assertEqual(request("select", alternate, second)["snapshot"], second_snapshot["snapshot"])
            ib.reqPositions.return_value = [positions[1], positions[3]]
            closed = request("reload", alternate, group["comboKey"], [second])
            self.assertEqual(closed["snapshot"]["reviews"], [])
            self.assertIn("Refresh positions", closed["snapshot"]["warnings"][0])
            self.assertEqual(review_group.call_count, 6)

    def test_roster_reviews_with_first_ticker_match_and_keeps_manual_selection(self):
        default = "short_strangle_rules.json"
        first_match, second_match = "frhc_1d_best_rules.json", "frhc_1d_refined_rules.json"
        data_dir = self.ruleset_directory([
            (default, "Default Short Strangle", 0.20),
            ("frhcx_1d_best_rules.json", "FRHCX Short Strangle", 0.11),
            (second_match, "FRHC Short Strangle", 0.29),
            (first_match, "FRHC Short Strangle", 0.14),
            ("zz_frhc_custom.json", "FRHC Short Strangle", 0.31),
        ])
        parser = argparse.ArgumentParser()
        service.add_spot_check_arguments(parser, data_dir / default)
        args = parser.parse_args([])
        args.account, args.demo = None, False
        expiry = (date.today() + timedelta(days=45)).strftime("%Y%m%d")
        ib = MagicMock()
        ib.isConnected.return_value = True
        ib.reqPositions.return_value = [
            SimpleNamespace(account="Account", position=-1, avgCost=100,
                            contract=service.check.Option(symbol, expiry, strike, right, "SMART", currency="USD"))
            for symbol in ("FRHC", "TEST") for right, strike in (("P", 90), ("C", 110))
        ]
        reviewed = []

        def review(ib, symbol, legs, args, stock_positions, **kwargs):
            reviewed.append((symbol, args.target_delta))
            for leg in legs.values():
                leg.mid_price = 1
            return service.GroupReview(100, 0.25, "HOLD", [], 0, 0, {}, {})

        with (
            patch.object(service, "DATA_DIR", data_dir), patch.object(service.check, "IB", return_value=ib),
            patch.object(service, "review_group", side_effect=review), patch.object(service, "PORTFOLIO_WAIT", 1),
            patch.object(service.check, "activate_ruleset", side_effect=service.check.shared_rules.load_ruleset),
        ):
            app = service.create_app(args)
            try:
                client = app.test_client()

                def request(**payload):
                    response = client.post("/api/portfolio", headers={"X-Dashboard-Refresh": "1"}, json=payload)
                    self.assertEqual(response.status_code, 200)
                    state = response.get_json()
                    for _ in range(3):
                        if state["status"] != "loading":
                            break
                        state = client.get("/api/portfolio", query_string={"after": state["revision"]}).get_json()
                    self.assertEqual(state["status"], "ready", state["message"])
                    return state

                roster = request(action="reload")
                frhc, fallback = roster["snapshot"]["reviews"]
                self.assertEqual((frhc["symbol"], frhc["rulesetKey"]), ("FRHC", first_match))
                self.assertEqual((fallback["symbol"], fallback["rulesetKey"]), ("TEST", default))
                self.assertEqual(reviewed, [("FRHC", 0.14), ("TEST", 0.20)])

                key = frhc["comboKey"]
                cached = request(action="select", ruleset=first_match, comboKey=key)
                self.assertTrue(cached["cached"])
                self.assertEqual(cached["snapshotRulesetKey"], first_match)
                self.assertEqual(len(reviewed), 2)

                refreshed = request(action="refresh", comboRulesets={key: second_match})
                chosen, fallback = refreshed["snapshot"]["reviews"]
                self.assertEqual((chosen["rulesetKey"], fallback["rulesetKey"]), (second_match, default))
                self.assertEqual(reviewed[-2:], [("FRHC", 0.29), ("TEST", 0.20)])
            finally:
                app.extensions["stop_portfolio_worker"]()
