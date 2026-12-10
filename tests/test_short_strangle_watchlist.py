import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, call as mock_call, patch

import short_strangle_watchlist as scanner


class WatchlistScannerTests(unittest.TestCase):
    def test_iv_rank_falls_back_to_latest_valid_daily_close(self):
        ib = MagicMock()
        ib.reqHistoricalData.return_value = [
            SimpleNamespace(date=date(2025, 12, 30), close=0.30),
            SimpleNamespace(date=date(2025, 12, 31), close=-1.0),
            SimpleNamespace(date=date(2025, 3, 1), close=0.20),
            SimpleNamespace(date=date(2025, 6, 1), close=0.60),
        ]
        rank, used_daily = scanner.underlying_iv_rank(ib, scanner.check.Stock("EXAMPLE", "SMART", "USD"), None,
                                                     scanner.TickerScan(ib, "EXAMPLE", 60))
        self.assertAlmostEqual(rank, 0.25)
        self.assertTrue(used_daily)

    def test_request_timeout_is_capped_by_the_remaining_ticker_time(self):
        ib = MagicMock()
        with patch.object(scanner.time, "monotonic", side_effect=[0, 58, 60]), redirect_stderr(io.StringIO()):
            progress = scanner.TickerScan(ib, "EXAMPLE", 60)
            self.assertEqual(progress.start("requesting the option chain"), 2)
            self.assertEqual(ib.RequestTimeout, 2)
            with self.assertRaisesRegex(TimeoutError, "ticker time limit reached"):
                progress.check_time()

    def test_reads_ticker_only_csv(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "tickers.csv"
            path.write_text("Ticker,\nDUOT,\nOMF\nOWL\nSTWD\nDUOT\n", encoding="utf-8-sig")
            self.assertEqual([entry.symbol for entry in scanner.read_watchlist(path)], ["DUOT", "OMF", "OWL", "STWD"])

    def test_tws_export_scan_uses_socket_and_reports_matched_strangle(self):
        class FixedDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 1, 1)

        def option(conid, strike, right):
            return scanner.check.Option("EXAMPLE", "20260215", strike, right, "SMART", conId=conid,
                                        currency="USD", tradingClass="EXAMPLE", multiplier="100")

        stock = scanner.check.Stock("EXAMPLE", "SMART", "USD", conId=1, primaryExchange="NASDAQ")
        put, call = option(2, 90, "P"), option(3, 115, "C")
        wrong_side = option(4, 105, "P")
        chain = SimpleNamespace(tradingClass="EXAMPLE", multiplier="100", exchange="SMART",
                                expirations={"20260215", "20260216"})
        ib = MagicMock()
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds

        ib.sleep.side_effect = sleep
        ib.reqSecDefOptParams.return_value = [chain]
        ib.reqHistoricalData.return_value = [
            SimpleNamespace(date=date(2025, 6, 1), close=0.60),
            SimpleNamespace(date=date(2025, 3, 1), close=0.20),
            SimpleNamespace(date=date(2025, 12, 31), close=0.30),
        ]
        ib.reqContractDetails.side_effect = [
            TimeoutError(),
            [SimpleNamespace(contract=stock)],
            [SimpleNamespace(contract=contract) for contract in (put, call, wrong_side)],
        ]
        ib.reqMktData.side_effect = [
            SimpleNamespace(bid=99.9, ask=100.1, marketDataType=1, impliedVolatility=0.40),
            SimpleNamespace(bid=-1, ask=-1, marketDataType=1),
            SimpleNamespace(bid=-1, ask=-1, marketDataType=1),
            SimpleNamespace(bid=1.1, ask=1.3, marketDataType=2, modelGreeks=SimpleNamespace(delta=-0.22, impliedVol=0.32)),
            SimpleNamespace(bid=0.7, ask=0.9, marketDataType=2, modelGreeks=SimpleNamespace(delta=0.19, impliedVol=0.27)),
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with TemporaryDirectory() as directory:
            export = Path(directory) / "Liquid.csv"
            export.write_text("COLUMN,0\nDES,TIMEOUT,STK,SMART/AMEX\nDES,EXAMPLE,STK,SMART/AMEX,,,,,\n"
                              "DES,EXAMPLE,STK,SMART/AMEX,,,,,\nDES,OTHER,STK,SMART/NYSE\n"
                              "DES,INDEX,IND,SMART/AMEX\n", encoding="utf-8")
            with (
                patch.object(scanner.check, "IB", return_value=ib),
                patch.object(scanner, "date", FixedDate),
                patch.object(scanner.time, "monotonic", side_effect=lambda: clock[0]),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                result = scanner.main(["--watchlists-dir", directory, "--watchlist", "liquid",
                                       "--host", "127.0.0.1", "--port", "7497", "--client-id", "901",
                                       "--market-data-type", "4"])
                self.assertEqual(result, 0, stderr.getvalue())
        ib.connect.assert_called_once_with("127.0.0.1", 7497, clientId=901, timeout=8, readonly=True)
        self.assertEqual(ib.reqMarketDataType.call_args_list, [mock_call(4), mock_call(2), mock_call(4)])
        timeout_query, stock_query, option_query = [request.args[0] for request in ib.reqContractDetails.call_args_list]
        self.assertEqual(timeout_query.symbol, "TIMEOUT")
        self.assertEqual((stock_query.symbol, stock_query.exchange, stock_query.primaryExchange),
                         ("EXAMPLE", "SMART", ""))
        self.assertEqual(option_query.lastTradeDateOrContractMonth, "20260215")
        ib.reqHistoricalData.assert_called_once_with(stock, endDateTime="", durationStr="52 W", barSizeSetting="1 day",
                                                     whatToShow="OPTION_IMPLIED_VOLATILITY", useRTH=True, timeout=30)
        ib.disconnect.assert_called_once()
        self.assertEqual([call.args[0].conId for call in ib.cancelMktData.call_args_list], [1, 2, 3, 2, 3])
        output = stdout.getvalue()
        self.assertIn("2026-02-15", output)
        self.assertIn("90 (-0.220)", output)
        self.assertIn("115 (+0.190)", output)
        self.assertIn("100.00 USD", output)
        self.assertIn("50.0%", output)
        self.assertIn("32.0%", output)
        self.assertIn("27.0%", output)
        self.assertIn("200.00 USD", output)
        self.assertIn("1,200.00 USD", output)
        self.assertIn("16.67%", output)
        self.assertIn("frozen", output)
        self.assertNotIn("OTHER", output)
        self.assertNotIn("INDEX", output)
        self.assertNotIn("TIMEOUT", output)
        progress = stderr.getvalue()
        self.assertIn("Connecting to TWS or IB Gateway", progress)
        self.assertIn("TIMEOUT | timed out while resolving stock contract; skipped", progress)
        self.assertIn("EXAMPLE | requesting the option chain", progress)
        self.assertIn("waiting for frozen option quotes", progress)
        self.assertIn("EXAMPLE | requesting 52-week IV history", progress)
        self.assertIn("EXAMPLE | complete", progress)
