import io
import json
import math
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from random import Random
from types import SimpleNamespace
from unittest.mock import Mock, patch

import csp_wheel_backtest as wheel
import csp_wheel_monte_carlo as optimizer
import csp_wheel_spot_check as spot


class WheelRulesTests(unittest.TestCase):
    def test_volatility_threshold_uses_only_prior_realized_volatility(self):
        rules = wheel.Rules(rv_days=5, regime_days=20, regime_percentile=99)
        start = date(2026, 6, 1)
        bars = [wheel.Bar(start + timedelta(days=index), 100.0) for index in range(25)]
        bars.append(wheel.Bar(start + timedelta(days=25), 110.0))
        readings = wheel.volatility_series(bars, rules)
        self.assertTrue(all(reading is None for reading in readings[:-1]))
        self.assertEqual(readings[-1].threshold, 0)
        self.assertTrue(readings[-1].high)
        self.assertAlmostEqual(readings[-1].realized, math.log(1.1) * math.sqrt(252) * 0.4)

    def test_entry_respects_cash_limit_and_trading_bar_spacing(self):
        rules = wheel.Rules(cash_limit=10_000, strike_step=0.5)
        state = wheel.Portfolio()
        bar = wheel.Bar(date(2026, 6, 22), 100)
        vol = wheel.Volatility(0.85, 0.70, 0.85)
        d1 = wheel.target_d1(rules.target_delta)
        review = wheel.review_day(state, bar, 10, vol, rules, d1)
        entry, = review.events
        self.assertEqual((entry.action, entry.put.quantity), ("SELL", 1))
        self.assertEqual(entry.fees, 0.50)
        self.assertEqual(entry.put.expiry, date(2026, 7, 24))
        self.assertLessEqual(state.committed, rules.cash_limit)

        review = wheel.review_day(state, bar, 14, vol, rules, d1)
        self.assertEqual(review.events, [])
        self.assertEqual(review.entry_status, "entry spacing not met")

    def test_roll_replaces_the_put_and_charges_one_fixed_commission(self):
        rules = wheel.Rules()
        put = wheel.Put(2, 120, date(2026, 7, 10))
        state = wheel.Portfolio([put])
        review = wheel.review_day(
            state, wheel.Bar(date(2026, 6, 22), 90), 10,
            wheel.Volatility(0.70, 0.80, 0.70), rules, wheel.target_d1(rules.target_delta),
        )
        roll, = review.events
        self.assertEqual(roll.action, "ROLL")
        self.assertEqual(roll.replacement.expiry, date(2026, 8, 14))
        self.assertEqual(roll.replacement.quantity, put.quantity)
        self.assertEqual(roll.fees, 0.50)
        self.assertAlmostEqual(roll.execution_cost(rules.half_spread), 40.50)
        self.assertEqual(state.puts, [roll.replacement])
        self.assertAlmostEqual(state.option_cash, roll.sell_credit - roll.buyback_cost - roll.fees)

    def test_expiry_assigns_only_in_the_money_puts_and_keeps_inventory_in_the_cap(self):
        day = date(2026, 7, 17)
        rules = wheel.Rules(contract_limit=2)
        state = wheel.Portfolio([wheel.Put(2, 100, day), wheel.Put(1, 95, day)])
        review = wheel.review_day(
            state, wheel.Bar(day, 95), 10, wheel.Volatility(0.8, 0.7, 0.8), rules,
            wheel.target_d1(rules.target_delta),
        )
        self.assertEqual([event.action for event in review.events], ["EXPIRE", "ASSIGN"])
        self.assertEqual([event.fees for event in review.events], [0.0, 0.0])
        self.assertEqual([event.execution_cost(rules.half_spread) for event in review.events], [0.0, 0.0])
        self.assertEqual([(event.open_puts, event.assigned_shares) for event in review.events], [(2, 0), (0, 200)])
        self.assertEqual(state.open_contracts, 0)
        self.assertEqual(state.assigned_lots, 2)
        self.assertEqual(state.assigned_cost, 20_000)
        self.assertEqual(state.committed, 20_000)
        self.assertEqual(review.entry_status, "contract limit reached")

    def test_backtest_records_spot_and_marked_pnl_after_each_event(self):
        rules = wheel.Rules(entry_spacing=1)
        first_day = date(2026, 6, 22)
        bars = [wheel.Bar(first_day, 100), wheel.Bar(first_day + timedelta(days=1), 75)]
        vol = wheel.Volatility(0.85, 0.70, 0.85)
        with patch.object(wheel, "volatility_series", return_value=[vol, vol]):
            result = wheel.run_backtest(bars, rules)

        first_sale, roll, second_sale = result.events
        self.assertEqual([event.action for event in result.events], ["SELL", "ROLL", "SELL"])
        self.assertEqual([event.spot for event in result.events], [100, 75, 75])
        self.assertEqual([(event.open_puts, event.assigned_shares) for event in result.events], [(2, 0), (2, 0), (4, 0)])
        self.assertEqual([event.fees for event in result.events], [0.50, 0.50, 0.50])
        fill_cost = rules.tranche_size * rules.half_spread * wheel.SHARES_PER_CONTRACT + 0.50
        self.assertAlmostEqual(first_sale.running_pnl, -fill_cost)
        self.assertAlmostEqual(roll.running_pnl, result.pnl + fill_cost)
        self.assertAlmostEqual(second_sale.running_pnl, result.pnl)

    def test_legacy_ruleset_fee_is_ignored(self):
        legacy = '{"schema_version": 1, "strategy": "csp_wheel", "parameters": {"fee": 0.65, "target_delta": 0.30}}'
        with patch.object(wheel.Path, "read_text", return_value=legacy):
            rules = wheel.load_rules()
        self.assertEqual(rules, wheel.Rules(target_delta=0.30))

    def test_default_backtest_uses_the_full_csv_range(self):
        first = wheel.Bar(date(2023, 6, 20), 100)
        last = wheel.Bar(date(2026, 12, 22), 120)
        vol = wheel.Volatility(0.85, 0.70, 0.85)
        with patch.object(wheel, "volatility_series", return_value=[vol, vol]):
            full = wheel.run_backtest([first, last], wheel.load_rules())
            bounded = wheel.run_backtest([first, last], wheel.load_rules(), end=date(2023, 12, 31))
            trailing = wheel.run_backtest([first, last], wheel.Rules(lookback_days=183))

        self.assertEqual((full.first_day, full.last_day), (first.day, last.day))
        self.assertEqual((bounded.first_day, bounded.last_day), (first.day, first.day))
        self.assertEqual((bounded.events[0].day, bounded.events[0].spot), (first.day, first.close))
        self.assertEqual((trailing.first_day, trailing.last_day), (last.day, last.day))

    def test_cli_replays_fit_dates_only_on_the_fitted_csv_without_explicit_dates(self):
        first = date(2023, 1, 1)
        bars = [wheel.Bar(first + timedelta(days=index), 100) for index in range(75)]
        fitted = json.dumps({
            "schema_version": 1, "strategy": "csp_wheel", "parameters": {"rv_days": 5, "regime_days": 20},
            "optimization_result": {"dataset": "agq_1d.csv", "start": "2023-02-01", "end": "2023-02-28"},
        })
        cases = [
            (["agq_1d.csv"], "2023-02-01 through 2023-02-28", False),
            (["slv_1d.csv"], "2023-01-26 through 2023-03-16", True),
            (["agq_1d.csv", "--start-date", "2023-02-15"], "2023-02-15 through 2023-03-16", False),
        ]
        for options, window, cross_dataset in cases:
            with self.subTest(options=options):
                output = io.StringIO()
                with (
                    patch("sys.argv", ["csp_wheel_backtest.py", *options, "--ruleset", "fitted.json"]),
                    patch.object(wheel.Path, "read_text", return_value=fitted),
                    patch.object(wheel, "read_bars", return_value=bars), redirect_stdout(output),
                ):
                    self.assertEqual(wheel.main(), 0)
                report = output.getvalue()
                modeled = next(line for line in report.splitlines() if "Modeled window" in line)
                self.assertIn(window, modeled)
                self.assertEqual("Cross-dataset backtest" in report, cross_dataset)


class OptimizerTests(unittest.TestCase):
    def test_wide_search_uses_available_warmup_and_keeps_execution_assumptions(self):
        base = wheel.Rules(cash_limit=10_000, half_spread=0.15)
        warmup_bars = 83
        bounds = optimizer.search_bounds(base, warmup_bars)
        rng = Random(1729)
        candidates = [optimizer.candidate_rules(base, rng, bounds, warmup_bars, None) for _ in range(100)]

        self.assertTrue(any(candidate.roll_dte > 120 for candidate in candidates))
        self.assertTrue(any(candidate.entry_spacing > 20 for candidate in candidates))
        self.assertTrue(any(candidate.rv_days != base.rv_days for candidate in candidates))
        self.assertTrue(any(candidate.regime_days != base.regime_days for candidate in candidates))
        for candidate in candidates:
            self.assertLessEqual(candidate.rv_days + candidate.regime_days, warmup_bars)
            self.assertEqual(replace(candidate, **{name: getattr(base, name) for name in bounds}), base)


class SpotCheckTests(unittest.TestCase):
    def test_live_snapshot_filters_account_and_reviews_completed_bars_read_only(self):
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz):
                return cls(2026, 12, 23, 12, tzinfo=tz)

        put = SimpleNamespace(symbol="AGQ", currency="USD", secType="OPT", right="P", multiplier="100",
                              lastTradeDateOrContractMonth="20270115", strike=90)
        stock = SimpleNamespace(symbol="AGQ", currency="USD", secType="STK")
        ib = Mock()
        ib.managedAccounts.return_value = ["A", "B"]
        ib.positions.return_value = [
            SimpleNamespace(account="A", contract=put, position=-1),
            SimpleNamespace(account="A", contract=stock, position=100, avgCost=90),
            SimpleNamespace(account="B", contract=stock, position=500, avgCost=90),
        ]
        bars = [SimpleNamespace(date=date(2026, 12, 23) - timedelta(days=offset), close=100)
                for offset in range(100, -1, -1)]
        argv = ["csp_wheel_spot_check.py", "AGQ", "--account", "A", "--last-entry", "2026-12-22"]
        output = io.StringIO()
        with (
            patch("sys.argv", argv), patch.object(spot, "datetime", FixedDatetime),
            patch.object(spot, "IB", return_value=ib), patch.object(spot, "fetch_bars", return_value=bars),
            patch.object(spot, "connect_with_client_id_retry", return_value=784) as connect,
            redirect_stdout(output),
        ):
            self.assertEqual(spot.main(), 0)
        connect.assert_called_once()
        self.assertTrue(connect.call_args.kwargs["readonly"])
        self.assertIn("2026-12-22 close", output.getvalue())
        self.assertIn("Short puts 1 | Shares counted as assigned 100", output.getvalue())
        self.assertIn("entry spacing not met", output.getvalue())
        ib.placeOrder.assert_not_called()
        ib.disconnect.assert_called_once()
