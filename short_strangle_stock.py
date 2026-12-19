"""Screen one stock ticker for a short strangle using the IBKR socket API."""

import argparse
import csv
import logging
from datetime import date

import short_strangle_watchlist as scanner


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker", help="Stock ticker to screen")
    scanner.add_scan_arguments(parser)
    args = parser.parse_args(argv)
    symbol = args.ticker.strip().upper()
    if not symbol:
        parser.error("Provide a stock ticker.")

    try:
        ruleset_label = scanner.apply_entry_targets(args)
        scanner.validate_scan_arguments(parser, args)
        scanner.print_rules(symbol, args, ruleset=ruleset_label)

        ib = scanner.connect_with_progress(args)
        progress = None
        try:
            today = date.today()
            progress = scanner.TickerScan(ib, symbol, args.ticker_timeout)
            underlying = scanner.resolve_stock(ib, scanner.WatchlistEntry(symbol), args, progress)
            values = scanner.scan_instrument(ib, underlying, today, args, progress, iv_history_duration="52 W")
            progress.report("complete")
        except TimeoutError as exc:
            reason = f" ({exc})" if str(exc) else ""
            step = progress.step if progress is not None else "starting scan"
            raise RuntimeError(f"Timed out while {step}{reason}.") from exc
        finally:
            ib.disconnect()
    except (ValueError, RuntimeError, OSError, csv.Error, scanner.ScanSkipped, scanner.RequestError) as exc:
        scanner.report(f"Error: {exc}")
        return 1

    print(f"\n{underlying.symbol} | One short contract per leg | {today.isoformat()}\n")
    scanner.print_table([(underlying.symbol, *values)], iv_rank_label="IV rank (52w)")
    print("\nMax return = midpoint premium / estimated standalone Reg T margin, before fees and slippage.")
    return 0


if __name__ == "__main__":
    logging.getLogger("ib_insync").setLevel(logging.CRITICAL)
    raise SystemExit(main())
