import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ibkr_historical as historical


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz):
        return cls(2026, 12, 23, 9, tzinfo=timezone.utc).astimezone(tz)


class HistoricalRangeTests(unittest.TestCase):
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
