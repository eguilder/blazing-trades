import io
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from types import SimpleNamespace

from short_strangle_backtest import (
    Bar, Leg, Trade, active_day_summary, bs_values, choose_strike, combo_delta, option_value, print_report,
    marked_pnl_curve, run_backtest, select_period, volatility_warmup,
)


class BacktestModelTests(unittest.TestCase):
    def test_call_and_put_delta_signs(self):
        call = bs_values(100, 110, 30 / 365, 0.30, 0.05, "C")
        put = bs_values(100, 90, 30 / 365, 0.30, 0.05, "P")
        self.assertGreater(call[1], 0)
        self.assertLess(put[1], 0)

    def test_strike_selection_respects_delta_cap(self):
        args = SimpleNamespace(strike_step=5.0, risk_free_rate=0.05)
        strike, delta, _ = choose_strike(100, date.today() + timedelta(days=45), date.today(), 0.30, 0.25, "C", args)
        self.assertLessEqual(abs(delta), 0.25)
        self.assertGreater(strike, 100)

    def test_entry_strike_is_near_requested_delta(self):
        args = SimpleNamespace(strike_step=5.0, risk_free_rate=0.05)
        _, delta, _ = choose_strike(100, date.today() + timedelta(days=45), date.today(), 0.30, 0.25, "P", args, enforce_cap=False)
        self.assertAlmostEqual(abs(delta), 0.25, delta=0.03)

    def test_combo_delta_is_signed_sum_of_open_legs(self):
        day = date(2026, 1, 13)
        args = SimpleNamespace(risk_free_rate=0.05)
        legs = {
            "P": Leg("P", 920, date(2026, 2, 27)),
            "C": Leg("C", 1080, date(2026, 2, 27)),
        }
        expected = sum(option_value(leg, 983.28, day, 0.30, args)[1] for leg in legs.values())
        self.assertAlmostEqual(combo_delta(legs, 983.28, day, 0.30, args), expected)
        self.assertLess(expected, 0)

    def test_active_day_summary_counts_non_exit_rows(self):
        day = date(2026, 1, 2)
        trades = [
            Trade(day, "REPOSITION", "P", None, None, None, None, 100, 1, "close", 0.4),
            Trade(day, "REPOSITION", "P", None, None, None, None, 100, 1, "open", 0.4),
            Trade(day, "EXIT", "P", None, None, None, None, 100, 1, "exit", 0.4),
        ]
        result = active_day_summary(trades)
        self.assertEqual(result[0][0], day)
        self.assertEqual(result[0][1], 2)
        self.assertEqual(result[0][2], {"REPOSITION": 2})

    def test_trade_report_aligns_signed_quantities_and_shows_daily_drawdown(self):
        day = date(2026, 1, 2)
        bars = [Bar(day + timedelta(days=i), close, close, close, close) for i, close in enumerate((100, 90, 95))]
        expiry = day + timedelta(days=45)
        trades = [
            Trade(day, "ENTRY", "P", expiry, 90, 0.2, 0, 100, 0, "entry"),
            Trade(day, "REPOSITION", "P", expiry, 90, 0.2, 0, 100, 0, "close old put"),
            Trade(day, "HEDGE", "STOCK", None, None, None, 100, 100, -1_234_500, "buy shares"),
            Trade(bars[-1].day, "HEDGE_EXIT", "STOCK", None, None, None, 95, 95, 1_172_775, "sell shares"),
        ]
        args = SimpleNamespace(ruleset="rules.json", entry_dte=45, entry_delta=0.25, replacement_delta=0.20,
                               alert_delta=0.25, threat_delta=0.35, close_review_delta=0.55,
                               vol_spike_ratio=1.25, vol_window=20)
        with redirect_stdout(io.StringIO()) as output:
            print_report(trades, -61_725, [], bars, args)

        table, summary = output.getvalue().split("\nTRADES\n", 1)[1].split("\nSUMMARY\n", 1)
        header, separator, *rows = table.strip().splitlines()
        self.assertEqual([cell.strip() for cell in header.split("|")][1:4], ["Action", "Qty", "Leg"])
        dividers = [i for i, char in enumerate(header) if char == "|"]
        self.assertEqual([i for i, char in enumerate(separator) if char == "+"], dividers)
        self.assertEqual([row.split("|")[2].strip() for row in rows], ["-1", "+1", "+12345", "-12345"])
        for row in rows:
            self.assertEqual([i for i, char in enumerate(row) if char == "|"], dividers)
        self.assertIn("Max Drawdown: 123,450.00", summary)

    def test_short_period_warms_up_with_configured_volatility_window(self):
        first_day = date(2026, 5, 1)
        closes = [100 + i % 3 for i in range(57)]
        bars = [Bar(first_day + timedelta(days=i), close, close, close, close) for i, close in enumerate(closes)]
        args = SimpleNamespace(start=str(bars[-2].day), end=None, vol_window=50, vol_baseline_window=215,
                               vol_spike_ratio=1.84, entry_dte=37, entry_delta=0.22, multiplier=100,
                               risk_free_rate=0.05, strike_step=5)
        selected = select_period(bars, args)
        self.assertEqual(selected, bars[-2:])
        warmup = volatility_warmup(bars, selected, args)
        self.assertEqual(warmup, bars[:-2])

        trades, pnl, _ = run_backtest(selected, args, warmup=warmup)
        self.assertEqual([trade.action for trade in trades], ["ENTRY", "ENTRY", "EXIT", "EXIT"])
        self.assertEqual({trade.day for trade in trades}, {bar.day for bar in selected})
        curve = marked_pnl_curve(selected, trades, args, warmup=warmup)
        self.assertAlmostEqual(curve[0], 0.0)
        self.assertAlmostEqual(curve[-1], pnl)

        args.vol_baseline_window = 50
        self.assertEqual(volatility_warmup(bars, bars[-52:], args), [])


if __name__ == "__main__":
    unittest.main()
