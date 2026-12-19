"""Screen one stock ticker for a short strangle using the IBKR socket API."""

import argparse
import csv
import logging
import sys
from datetime import date
from pathlib import Path

import short_strangle_rules as rules
import short_strangle_watchlist as scanner
from short_strangle_spot_check import print_block


def load_entry_targets(path):
    if path.suffix.lower() == ".json":
        parameters = rules.load_ruleset(path)["parameters"]
    else:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if reader.fieldnames != ["parameter", "value"]:
                raise ValueError(f"Ruleset {path} must have a parameter,value header.")
            parameters = {}
            for row in reader:
                name = row["parameter"].strip()
                value = row["value"]
                if not name or value is None or None in row:
                    raise ValueError(f"Ruleset {path} has an invalid row at line {reader.line_num}.")
                if name in parameters:
                    raise ValueError(f"Ruleset {path} repeats {name}.")
                parameters[name] = value.strip()

    try:
        dte = float(parameters["entry_dte"])
        delta = float(parameters["entry_delta"])
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Ruleset {path} must contain numeric entry_dte and entry_delta values.") from exc
    if not dte.is_integer():
        raise ValueError(f"Ruleset {path} entry_dte must be a whole number.")
    return int(dte), delta


def print_rules(symbol, args):
    min_dte = max(1, args.dte - args.dte_window)
    max_dte = args.dte + args.dte_window
    print_block("RULES", [
        f"Short-strangle entry scan for {symbol}",
        f"Ruleset: {args.ruleset or 'built-in defaults'}",
        f"Expiration: target {args.dte} DTE, trying the closest listed expiry first within {min_dte}-{max_dte} DTE",
        "Pair: one out-of-the-money put and call sharing an expiry and trading class",
        f"Strikes: target |delta| {args.delta:g} using 30-day underlying IV, with the latest daily IV as a fallback",
        f"Strike qualification: try up to {args.strikes_per_side} nearby strikes per side",
    ])
    sys.stdout.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker", help="Stock ticker to screen")
    parser.add_argument("--ruleset", type=Path, help="CSV or JSON ruleset supplying the entry DTE and delta")
    scanner.add_scan_arguments(parser)
    parser.set_defaults(dte=None, delta=None)
    args = parser.parse_args(argv)
    symbol = args.ticker.strip().upper()
    if not symbol:
        parser.error("Provide a stock ticker.")

    try:
        dte, delta = scanner.DEFAULT_DTE, scanner.DEFAULT_DELTA
        if args.ruleset is not None:
            args.ruleset = args.ruleset.expanduser()
            dte, delta = load_entry_targets(args.ruleset)
        if args.dte is None:
            args.dte = dte
        if args.delta is None:
            args.delta = delta
        scanner.validate_scan_arguments(parser, args)
        print_rules(symbol, args)

        ib = scanner.connect_with_progress(args)
        try:
            today = date.today()
            progress = scanner.TickerScan(ib, symbol, args.ticker_timeout)
            progress.start("resolving stock contract")
            underlying = scanner.resolve_underlying(ib, scanner.WatchlistEntry(symbol), args)
            if underlying is None:
                raise scanner.ScanSkipped("no unique stock contract found in TWS")
            if underlying.currency != "USD":
                raise scanner.ScanSkipped("the margin estimate requires a USD stock contract")
            values = scanner.scan_instrument(ib, underlying, today, args, progress)
            progress.report("complete")
        except TimeoutError as exc:
            reason = f" ({exc})" if str(exc) else ""
            raise RuntimeError(f"Timed out while {progress.step}{reason}.") from exc
        finally:
            ib.disconnect()
    except (ValueError, RuntimeError, OSError, csv.Error, scanner.ScanSkipped, scanner.RequestError) as exc:
        scanner.report(f"Error: {exc}")
        return 1

    print(f"\n{underlying.symbol} | One short contract per leg | {today.isoformat()}\n")
    scanner.print_table([(underlying.symbol, *values)])
    print("\nMax return = midpoint premium / estimated standalone Reg T margin, before fees and slippage.")
    return 0


if __name__ == "__main__":
    logging.getLogger("ib_insync").setLevel(logging.CRITICAL)
    raise SystemExit(main())
