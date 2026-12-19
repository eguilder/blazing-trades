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
    def test_iv_history_orders_and_discards_invalid_daily_closes(self):
        ib = MagicMock()
        ib.reqHistoricalData.return_value = [
            SimpleNamespace(date=date(2025, 12, 30), close=0.30),
            SimpleNamespace(date=date(2025, 12, 31), close=-1.0),
            SimpleNamespace(date=date(2025, 3, 1), close=0.20),
            SimpleNamespace(date=date(2025, 6, 1), close=0.60),
        ]
        closes = scanner.underlying_iv_history(ib, scanner.check.Stock("EXAMPLE", "SMART", "USD"),
                                               scanner.TickerScan(ib, "EXAMPLE", 60))
        self.assertEqual(closes, [0.20, 0.60, 0.30])

    def test_request_timeout_is_capped_by_the_remaining_ticker_time(self):
        ib = MagicMock()
        with patch.object(scanner.time, "monotonic", side_effect=[0, 58, 60]), redirect_stderr(io.StringIO()):
            progress = scanner.TickerScan(ib, "EXAMPLE", 60)
            self.assertEqual(progress.start("requesting option strike and expiry metadata"), 2)
            self.assertEqual(ib.RequestTimeout, 2)
            with self.assertRaisesRegex(TimeoutError, "ticker time limit reached"):
                progress.check_time()

    def test_reads_ticker_only_csv(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "tickers.csv"
            path.write_text("Ticker,\nDUOT,\nOMF\nOWL\nSTWD\nDUOT\n", encoding="utf-8-sig")
            self.assertEqual([entry.symbol for entry in scanner.read_watchlist(path)], ["DUOT", "OMF", "OWL", "STWD"])

    def test_ruleset_supplies_entry_targets_unless_overridden(self):
        with TemporaryDirectory() as directory:
            export = Path(directory) / "watchlist.csv"
            export.write_text("QLYS\n", encoding="utf-8")
            ruleset = Path(directory) / "entry.csv"
            ruleset.write_text("parameter,value\nentry_dte,37\nentry_delta,0.18\n", encoding="utf-8")
            for flags, filename, targets in (
                ([], "short_strangle_rules.json", (45, 0.25)),
                (["--ruleset", str(ruleset)], "entry.csv", (37, 0.18)),
                (["--ruleset", str(ruleset), "--delta", "0.22"], "entry.csv", (37, 0.22)),
            ):
                with (self.subTest(flags=flags), redirect_stdout(io.StringIO()) as output,
                      redirect_stderr(io.StringIO()),
                      patch.object(scanner, "connect_with_progress", side_effect=RuntimeError("stop before IBKR")) as connect):
                    self.assertEqual(scanner.main(["--watchlist", str(export), *flags]), 1)
                    args = connect.call_args.args[0]
                    self.assertEqual((args.dte, args.delta), targets)
                    self.assertEqual(args.dte_window, 18)
                    self.assertIn(f"{targets[0] - 18}-{targets[0] + 18} DTE", output.getvalue())
                    self.assertIn(filename, output.getvalue())

    def test_implied_move_scan_reports_two_strikes_even_without_option_quotes(self):
        ib = MagicMock()
        stock = scanner.check.Stock("EXAMPLE", "SMART", "USD", conId=1)
        expiry = date(2026, 2, 15)
        chain = SimpleNamespace(exchange="SMART", strikes=range(50, 151), tradingClass="EXAMPLE",
                                multiplier="100", expirations={"20260215", "20260216"})
        args = SimpleNamespace(strikes_per_side=4, delta=0.20, quote_wait=0.5, market_data_type=1,
                               dte=45, dte_window=14, exchange="SMART")

        def qualify(*contracts):
            for conid, contract in enumerate(contracts, start=2):
                contract.conId = conid
            return contracts

        ib.reqSecDefOptParams.return_value = [chain]
        ib.qualifyContracts.side_effect = qualify
        ib.reqMktData.return_value = SimpleNamespace(bid=-1, ask=-1)
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds

        ib.sleep.side_effect = sleep
        with (redirect_stderr(io.StringIO()),
              patch.object(scanner, "stock_spot", return_value=(100, 1, "", 0.40)),
              patch.object(scanner.time, "monotonic", side_effect=lambda: clock[0])):
            row = scanner.scan_instrument(ib, stock, date(2026, 1, 1), args, scanner.TickerScan(ib, "EXAMPLE", 60))

        self.assertEqual(row[2:8], (expiry.isoformat(), "45", "90", "-", "114", "-"))
        self.assertEqual(row[8:12], ("-", "-", "-", "incomplete option quotes"))
        self.assertEqual(ib.reqMktData.call_count, 2)
        self.assertEqual(ib.cancelMktData.call_count, 2)
        ib.reqContractDetails.assert_not_called()
        ib.qualifyContracts.assert_called_once()
        qualified = ib.qualifyContracts.call_args.args
        self.assertEqual({(c.right, c.strike) for c in qualified}, {("P", 90), ("C", 114)})
        self.assertTrue(all(c.lastTradeDateOrContractMonth == "20260215" for c in qualified))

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
        chain = SimpleNamespace(tradingClass="EXAMPLE", multiplier="100", exchange="SMART",
                                expirations={"20260215", "20260216"}, strikes={90, 114, 115})
        ib = MagicMock()
        ib.qualifyContracts.side_effect = [[put], [call]]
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
        ]
        ib.reqMktData.side_effect = [
            SimpleNamespace(bid=99.9, ask=100.1, marketDataType=1, impliedVolatility=None),
            SimpleNamespace(bid=-1, ask=-1, marketDataType=1),
            SimpleNamespace(bid=-1, ask=-1, marketDataType=1),
            SimpleNamespace(bid=1.1, ask=1.3, marketDataType=2, modelGreeks=SimpleNamespace(delta=-0.34, impliedVol=0.32)),
            SimpleNamespace(bid=0.7, ask=0.9, marketDataType=2, modelGreeks=SimpleNamespace(delta=0.19, impliedVol=0.27)),
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with TemporaryDirectory() as directory:
            export = Path(directory) / "Liquid.csv"
            export.write_text("\n# TWS export\nCOLUMN;0;;\nDES;TIMEOUT;STK;SMART/AMEX\n"
                              "DES;EXAMPLE;STK;SMART/NASDAQ;;;;;\nDES;EXAMPLE;STK;SMART/NASDAQ;;;;;\n"
                              "DES;INDEX;IND;SMART/AMEX\n", encoding="utf-8-sig")
            with (
                patch.object(scanner.check, "IB", return_value=ib),
                patch.object(scanner, "date", FixedDate),
                patch.object(scanner.time, "monotonic", side_effect=lambda: clock[0]),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                result = scanner.main(["--watchlists-dir", directory, "--watchlist", "liquid",
                                       "--host", "127.0.0.1", "--port", "7497", "--client-id", "901",
                                       "--market-data-type", "4", "--dte", "43", "--dte-window", "12", "--delta", "0.22"])
                self.assertEqual(result, 0, stderr.getvalue())
        ib.connect.assert_called_once_with("127.0.0.1", 7497, clientId=901, timeout=8, readonly=True)
        self.assertEqual(ib.reqMarketDataType.call_args_list, [mock_call(4), mock_call(2), mock_call(4)])
        timeout_query, stock_query = [request.args[0] for request in ib.reqContractDetails.call_args_list]
        self.assertEqual(timeout_query.symbol, "TIMEOUT")
        self.assertEqual((stock_query.symbol, stock_query.exchange, stock_query.primaryExchange),
                         ("EXAMPLE", "SMART", ""))
        self.assertEqual([[(c.right, c.strike) for c in request.args] for request in ib.qualifyContracts.call_args_list],
                         [[("P", 90), ("C", 114)], [("C", 115)]])
        ib.reqHistoricalData.assert_called_once_with(stock, endDateTime="", durationStr="52 W", barSizeSetting="1 day",
                                                     whatToShow="OPTION_IMPLIED_VOLATILITY", useRTH=True, timeout=30)
        ib.disconnect.assert_called_once()
        self.assertEqual([call.args[0].conId for call in ib.cancelMktData.call_args_list], [1, 2, 3, 2, 3])
        output = stdout.getvalue()
        self.assertLess(output.index("RULES"), output.index("IV rank (52w)"))
        self.assertIn("Ruleset: Short Strangle Strategy", output)
        self.assertIn("target 43 DTE", output)
        self.assertIn("31-55 DTE", output)
        self.assertIn("target |delta| 0.22", output)
        self.assertIn("2026-02-15", output)
        self.assertIn("90 (-0.340)", output)
        self.assertIn("115 (+0.190)", output)
        self.assertIn("100.00 USD", output)
        self.assertIn("25.0%", output)
        self.assertIn("strikes use latest daily IV", output)
        self.assertIn("32.0%", output)
        self.assertIn("27.0%", output)
        self.assertIn("200.00 USD", output)
        self.assertIn("1,200.00 USD", output)
        self.assertIn("16.67%", output)
        self.assertIn("frozen", output)
        self.assertNotIn("INDEX", output)
        self.assertNotIn("TIMEOUT", output)
        progress = stderr.getvalue()
        self.assertIn("Connecting to TWS or IB Gateway", progress)
        self.assertIn("TIMEOUT | timed out while resolving stock contract; skipped", progress)
        self.assertIn("EXAMPLE | requesting option strike and expiry metadata", progress)
        self.assertIn("waiting for frozen option quotes", progress)
        self.assertIn("EXAMPLE | requesting 52-week IV history", progress)
        self.assertIn("EXAMPLE | complete", progress)
