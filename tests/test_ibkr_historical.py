import io
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ibkr_historical as historical


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz):
        return cls(2026, 12, 23, 9, tzinfo=timezone.utc).astimezone(tz)


class HistoricalRangeTests(unittest.TestCase):
    def test_default_output_uses_lowercase_ticker_and_requested_interval(self):
        for interval in ("1d", "2H", "5m"):
            with self.subTest(interval=interval), patch("sys.argv", ["ibkr_historical.py", "WING", "1y", interval]):
                args = historical.parse_args()
                self.assertEqual(args.ticker, "WING")
                self.assertEqual(args.output.as_posix(), f"data/wing_{interval.lower()}.csv")

    def test_explicit_output_preserves_path(self):
        with patch("sys.argv", ["ibkr_historical.py", "WING", "1y", "1d", "--output", "MyFile.csv"]):
            self.assertEqual(str(historical.parse_args().output), "MyFile.csv")

    def test_average_close_uses_filtered_daily_closes_without_writing_csv(self):
        for symbol, security_type, exchange, units in (
            ("AGQ", "STK", "SMART", "USD"), ("SPX", "IND", "CBOE", "index points"),
        ):
            with self.subTest(symbol=symbol):
                argv = ["ibkr_historical.py", symbol, "1y", "1d", "--start-date", "2023-01-01", "--average-close"]
                ib = Mock()
                ib.qualifyContracts.side_effect = lambda contract: [contract]
                ib.reqHistoricalData.return_value = [
                    SimpleNamespace(date=date(2022, 12, 30), close=100, average=100),
                    SimpleNamespace(date=date(2023, 1, 3), close=20, average=30),
                    SimpleNamespace(date=date(2023, 1, 4), close=25, average=35),
                ]
                report = io.StringIO()
                with (
                    patch("sys.argv", argv), patch.dict("os.environ", {"IB_STOCK_EXCHANGE": "SMART"}),
                    patch.object(historical, "datetime", FixedDatetime), patch.object(historical, "IB", return_value=ib),
                    patch.object(historical, "connect_with_client_id_retry", return_value=782),
                    patch.object(historical, "write_csv") as write_csv, redirect_stdout(report),
                ):
                    self.assertEqual(historical.main(), 0)

                contract = ib.reqHistoricalData.call_args.args[0]
                self.assertEqual((contract.secType, contract.exchange), (security_type, exchange))
                self.assertIn(f"{symbol} average daily close: 22.5000 {units} (2 bars)", report.getvalue())
                self.assertIn(f"Estimated total P&L at 2023-01-04: +5.00 {units}", report.getvalue())
                write_csv.assert_not_called()
                ib.disconnect.assert_called_once()

    def test_annualized_return_accounts_for_when_each_unit_is_bought(self):
        dates = [date(2021, 1, 4), date(2022, 1, 4), date(2023, 1, 4)]
        for prices, expected in [([100, 110, 121], 0.10), ([100, 80, 64], -0.20), ([100, 100, 100], 0.0)]:
            with self.subTest(prices=prices):
                self.assertAlmostEqual(historical.annualized_purchase_return(list(zip(dates, prices))), expected)
        self.assertIsNone(historical.annualized_purchase_return([(dates[0], 100)]))

    def test_unresolved_contract_stops_before_historical_requests(self):
        argv = ["ibkr_historical.py", "MISSING", "1y", "1d"]
        ib = Mock()
        ib.qualifyContracts.return_value = []
        with (
            patch("sys.argv", argv), patch.object(historical, "IB", return_value=ib),
            patch.object(historical, "connect_with_client_id_retry", return_value=782), redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(SystemExit, "could not resolve MISSING"):
                historical.main()

        ib.reqHistoricalData.assert_not_called()
        ib.disconnect.assert_called_once()

    def test_index_flag_accepts_an_explicit_exchange_and_currency(self):
        argv = ["ibkr_historical.py", "DAX", "1y", "1d", "--security-type", "index",
                "--exchange", "EUREX", "--currency", "EUR"]
        with patch("sys.argv", argv):
            args = historical.parse_args()
        self.assertEqual((args.security_type, args.exchange, args.currency), ("index", "EUREX", "EUR"))

    def test_start_date_anchors_the_lookback(self):
        argv = ["ibkr_historical.py", "AGQ", "1y", "1d", "--start-date", "2023-01-01"]
        ib = Mock()
        ib.reqHistoricalData.return_value = [
            SimpleNamespace(date=day)
            for day in (date(2022, 12, 31), date(2023, 1, 1), date(2023, 12, 31), date(2024, 1, 1))
        ]

        with patch("sys.argv", argv), patch.object(historical, "datetime", FixedDatetime):
            args = historical.parse_args()
            bars = historical.fetch_bars(
                ib, object(), args.years, args.timeframe_minutes, 0, start_date=args.start_date,
            )

        ib.reqHistoricalData.assert_called_once()
        self.assertEqual(ib.reqHistoricalData.call_args.kwargs["endDateTime"], "20240101 00:00:00 UTC")
        self.assertEqual(ib.reqHistoricalData.call_args.kwargs["durationStr"], "365 D")
        self.assertEqual([bar.date for bar in bars], [date(2023, 1, 1), date(2023, 12, 31)])

    def test_fractional_lookback_includes_warmup_and_all_2023_trading_dates(self):
        argv = ["ibkr_historical.py", "AGQ", "--start-date", "2022-07-01", "--output", "agq.csv", "1.5y", "1d"]
        ib = Mock()
        ib.reqHistoricalData.side_effect = [
            [SimpleNamespace(date=date(2023, 12, 29)), SimpleNamespace(date=date(2023, 12, 31))],
            [SimpleNamespace(date=date(2022, 6, 30)), SimpleNamespace(date=date(2022, 7, 1))],
        ]
        with patch("sys.argv", argv), patch.object(historical, "datetime", FixedDatetime):
            args = historical.parse_args()
            bars = historical.fetch_bars(
                ib, object(), args.years, args.timeframe_minutes, 0, start_date=args.start_date,
            )

        first_request = ib.reqHistoricalData.call_args_list[0].kwargs
        self.assertEqual(first_request["endDateTime"], "20231231 00:00:00 UTC")
        self.assertEqual(first_request["durationStr"], "365 D")
        self.assertEqual(ib.reqHistoricalData.call_count, 2)
        self.assertEqual([bar.date for bar in bars], [date(2022, 7, 1), date(2023, 12, 29)])
