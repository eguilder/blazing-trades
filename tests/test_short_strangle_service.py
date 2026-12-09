import argparse
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import short_strangle_service as service


class ComboSnapshotTests(unittest.TestCase):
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

        def review(ib, symbol, legs, args, stock_positions, *, progress, cache):
            for leg in legs.values():
                leg.mid_price = 1
                leg.theta = -0.4
            return SimpleNamespace(replacements={}, replacement_issues={}, spot=100, historical_vol=0.25,
                                   hedge_shares=0, stock_shares=0, reasons=[], action_label="HOLD")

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

        with (
            patch.object(service.check, "IB", return_value=ib),
            patch.object(service.check, "activate_ruleset", side_effect=service.check.shared_rules.load_ruleset),
            patch.object(service, "review_group", side_effect=review) as review_group,
            patch.object(service, "request_position_quote", return_value=(SimpleNamespace(theta=-0.15), 0.5, 0.5)),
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
