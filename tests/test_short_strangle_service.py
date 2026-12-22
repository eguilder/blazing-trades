import argparse
import asyncio
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import short_strangle_service as service


class ComboSnapshotTests(unittest.TestCase):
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
        parser = argparse.ArgumentParser()
        service.add_spot_check_arguments(parser, service.DATA_DIR / default)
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
            patch.object(service.check, "IB", return_value=ib),
            patch.object(service.check, "activate_ruleset", side_effect=service.check.shared_rules.load_ruleset),
            patch.object(service, "review_group", side_effect=review) as review_group,
            patch.object(service, "PORTFOLIO_WAIT", 1),
        ):
            app = service.create_app(args)
            self.addCleanup(app.extensions["stop_portfolio_worker"])
            client = app.test_client()

            def request(action, ruleset, combo=None):
                response = client.post("/api/portfolio", headers={"X-Dashboard-Refresh": "1"},
                                       json={"action": action, "ruleset": ruleset, "comboKey": combo})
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
