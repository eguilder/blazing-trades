import argparse
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import short_strangle_service as service


class ComboSnapshotTests(unittest.TestCase):
    def test_ruleset_selection_and_reload_are_scoped_to_the_combo(self):
        expiry = (date.today() + timedelta(days=45)).strftime("%Y%m%d")
        positions = []
        for con_id, (right, strike) in enumerate(
            [("P", 80), ("P", 90), ("C", 110), ("C", 120)], start=1
        ):
            contract = service.check.Option("TEST", expiry, strike, right, "SMART",
                                            conId=con_id, multiplier="100", currency="USD")
            positions.append(SimpleNamespace(account="Account", contract=contract, position=-1, avgCost=100))

        def review(ib, symbol, legs, args, stock_positions, *, progress, cache):
            for leg in legs.values():
                leg.mid_price = 1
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
            first, second = [group["comboKey"] for group in roster["snapshot"]["reviews"]]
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
