import json
import subprocess
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest.mock import patch

import short_strangle_monte_carlo as optimizer
import short_strangle_rules as rules


class OptimizerSearchTests(unittest.TestCase):
    def test_default_and_custom_ruleset(self):
        argv = ["short_strangle_monte_carlo.py", "data/wing_1d.csv", "500"]
        with patch.object(sys, "argv", argv):
            self.assertEqual(optimizer.parse_args().ruleset, rules.DEFAULT_RULESET_PATH)
        with patch.object(sys, "argv", argv + ["--ruleset", "custom.json"]):
            self.assertEqual(optimizer.parse_args().ruleset, Path("custom.json"))

    def test_mixed_mutations_explore_beyond_the_previous_bounds(self):
        parameters = rules.load_ruleset(rules.DEFAULT_RULESET_PATH)["parameters"]
        parameters.update(risk_roll_delta=0.40, risk_reposition_delta=0.32)
        rng = Random(1729)

        candidates = [optimizer.mutate(parameters, rng, 1.0, 250, "mixed", True) for _ in range(100)]

        self.assertTrue(any(candidate["entry_dte"] > 70 for candidate in candidates))
        self.assertTrue(any(candidate["roll_dte"] > 35 for candidate in candidates))
        self.assertTrue(any(candidate["vol_window"] > 60 for candidate in candidates))
        self.assertTrue(any(candidate["replacement_delta"] > 0.30 for candidate in candidates))
        for candidate in candidates:
            self.assertEqual(optimizer.reposition_gaps(candidate), (0, 0))
            self.assertEqual(candidate["risk_roll_delta"], 0.40)
            self.assertEqual(candidate["risk_reposition_delta"], 0.32)
            self.assertGreaterEqual(candidate["vol_baseline_window"], candidate["vol_window"] + 5)

    def test_saved_ruleset_replays_optimizer_dates_costs_and_metrics(self):
        root = Path(optimizer.__file__).parent
        with TemporaryDirectory() as folder:
            dataset = Path(folder) / "test_1d.csv"
            first_day = date(2023, 1, 2)
            lines = ["timestamp,open,high,low,close"]
            for index in range(420):
                close = 100 + index % 17
                lines.append(f"{first_day + timedelta(days=index)},{close},{close},{close},{close}")
            dataset.write_text("\n".join(lines), encoding="utf-8")
            subprocess.run([
                sys.executable, str(root / "short_strangle_monte_carlo.py"), str(dataset), "2",
                "--ruleset", str(rules.DEFAULT_RULESET_PATH), "--cost-per-trade", "7.50",
            ], check=True, capture_output=True, text=True)

            fitted = dataset.with_name("test_1d_best_rules.json")
            saved = json.loads(fitted.read_text(encoding="utf-8"))
            metrics = saved["optimization_result"]
            self.assertEqual(metrics["start"], first_day.isoformat())
            self.assertGreater(metrics["trade_rows"], 0)
            backtest = [sys.executable, str(root / "short_strangle_backtest.py"), "--ruleset", str(fitted)]
            report = subprocess.check_output([*backtest, str(dataset)], text=True)
            self.assertIn(f"Backtest period: {metrics['start']} to {metrics['end']}", report)
            for label, key in (
                ("Gross P&L", "total_pnl"), ("Net P&L", "net_pnl"), ("Estimated costs", "estimated_trade_cost"),
                ("Gross Max Drawdown", "max_drawdown"), ("Selection score", "score"),
            ):
                self.assertIn(f"{label}: {metrics[key]:,.2f}", report)
            self.assertIn(f"Trade cash-flow rows: {metrics['trade_rows']}", report)

            cross_dataset = dataset.with_name("other_1d.csv")
            cross_dataset.write_text("\n".join(lines), encoding="utf-8")
            cross_report = subprocess.check_output([*backtest, str(cross_dataset)], text=True)
            self.assertIn("cross-dataset backtest", cross_report)
            self.assertIn("Fitted on: test_1d.csv", cross_report)
            self.assertNotIn(f"Backtest period: {metrics['start']} to {metrics['end']}", cross_report)
