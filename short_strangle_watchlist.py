"""Screen a TWS watchlist export for short strangles using the IBKR socket API."""

import argparse
import csv
import logging
import math
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist

import short_strangle_rules as rules

# The spot-check module sets up the event loop needed when ib_insync imports on Python 3.14.
import short_strangle_spot_check as check
from ib_insync import Contract, RequestError  # noqa: E402
from ibkr_connection import connect_with_client_id_retry, preferred_client_id


DEFAULT_WATCHLIST_DIR = Path(__file__).resolve().parent / "data" / "watchlists"
DEFAULT_DTE = 45
DEFAULT_DELTA = 0.20
QUOTE_LABELS = {2: "frozen", 3: "delayed", 4: "frozen delayed"}


def report(message):
    print(message, file=sys.stderr, flush=True)


class TickerScan:
    def __init__(self, ib, symbol, timeout):
        self.ib = ib
        self.symbol = symbol
        self.deadline = time.monotonic() + timeout
        self.step = "starting scan"

    def report(self, message):
        report(f"{self.symbol} | {message}")

    def start(self, step, limit=30):
        self.step = step
        seconds = min(limit, self.deadline - time.monotonic())
        if seconds <= 0:
            raise TimeoutError("ticker time limit reached")
        self.ib.RequestTimeout = seconds
        self.report(f"{step} (up to {seconds:.1f}s)")
        return seconds

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("ticker time limit reached")


class ScanSkipped(Exception):
    pass


@dataclass(frozen=True)
class WatchlistEntry:
    symbol: str
    exchange: str = ""
    sec_type: str = "STK"
    conid: int = 0


@dataclass(frozen=True)
class OptionQuote:
    contract: Contract
    delta: float | None
    iv: float | None
    bid: float
    ask: float
    data_status: int

    @property
    def midpoint(self):
        return (self.bid + self.ask) / 2


def watchlist_files(directory):
    if not directory.exists():
        return []
    return sorted(path for path in directory.iterdir() if path.is_file() and path.suffix.lower() in {".txt", ".csv"})


def select_watchlist(selection, exports):
    direct = Path(selection).expanduser()
    if direct.is_file():
        return direct
    matches = [path for path in exports if selection.casefold() in (path.stem.casefold(), path.name.casefold())]
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"Watchlist {selection!r} is missing or ambiguous. Pass the full path to the TWS export.")


def read_watchlist(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        first_delimited_line = next(
            (line for line in stream if not line.lstrip().startswith("#") and ("," in line or ";" in line)), ""
        )
        delimiter = ";" if ";" in first_delimited_line.partition(",")[0] else ","
        stream.seek(0)
        entries = []
        for row in csv.reader(stream, delimiter=delimiter):
            fields = [field.strip() for field in row]
            while fields and not fields[-1]:
                fields.pop()
            if not fields or not fields[0] or fields[0].startswith("#"):
                continue
            kind = fields[0].upper()
            if kind == "CON" and len(fields) >= 2 and fields[1].isdigit() and int(fields[1]) > 0:
                entries.append(WatchlistEntry(fields[1], fields[2] if len(fields) > 2 else "", "", int(fields[1])))
            elif kind == "SYM" and len(fields) >= 2 and fields[1]:
                entries.append(WatchlistEntry(fields[1], fields[2] if len(fields) > 2 else ""))
            elif kind == "DES" and len(fields) >= 3 and fields[1] and fields[2]:
                entries.append(WatchlistEntry(fields[1], fields[3] if len(fields) > 3 else "", fields[2].upper()))
            elif len(fields) == 1 and kind not in {"SYMBOL", "TICKER", "COLUMN", "H", "DES", "SYM", "CON"}:
                entries.append(WatchlistEntry(fields[0]))
        return list(dict.fromkeys(entries))


def connect(args):
    ib = check.IB()
    ib.RequestTimeout = 30
    connect_with_client_id_retry(ib, args.host, args.port, args.client_id, timeout=8, readonly=True)
    try:
        ib.reqMarketDataType(args.market_data_type)
    except Exception:
        ib.disconnect()
        raise
    return ib


def connect_with_progress(args):
    endpoint = f"TWS or IB Gateway at {args.host}:{args.port} (client ID {args.client_id})"
    report(f"Connecting to {endpoint}...")
    try:
        ib = connect(args)
    except TimeoutError as exc:
        raise RuntimeError(f"Timed out waiting for {endpoint}.") from exc
    except Exception as exc:
        raise RuntimeError(f"Could not connect to {endpoint}. {exc}") from exc
    report("Connected.")
    return ib


def resolve_underlying(ib, entry, args):
    route, separator, primary_hint = entry.exchange.upper().replace(":", "/").partition("/")
    if entry.conid:
        qualified = ib.qualifyContracts(Contract(conId=entry.conid, exchange=route or args.stock_exchange))
    elif entry.sec_type == "STK":
        # Exported routing hints can be stale. Resolve the ticker and currency
        # first, then use the exchange hint only to disambiguate listings.
        contract = check.Stock(entry.symbol.upper(), args.stock_exchange, args.currency)
        by_id = {detail.contract.conId: detail.contract for detail in ib.reqContractDetails(contract)
                 if detail.contract.conId and detail.contract.secType == "STK"}
        qualified = list(by_id.values())
        if len(qualified) > 1:
            hint = primary_hint if separator else route
            if hint and hint != "SMART":
                qualified = [stock for stock in qualified if stock.primaryExchange == hint]
    else:
        return None
    if len(qualified) != 1:
        return None
    underlying = qualified[0]
    if underlying.secType != "STK":
        return None
    if not entry.conid:
        underlying.exchange = args.stock_exchange
    return underlying


def resolve_stock(ib, entry, args, progress):
    progress.start("resolving stock contract")
    underlying = resolve_underlying(ib, entry, args)
    if underlying is None:
        raise ScanSkipped("no unique stock contract found in TWS")
    if underlying.currency != "USD":
        raise ScanSkipped("the margin estimate requires a USD stock contract")
    return underlying


def valid_iv(value):
    return check.valid_number(value) and 0 < float(value) < 1e100


def stock_spot(ib, underlying, wait):
    ticker = ib.reqMktData(underlying, "106,221", False, False)
    try:
        start = time.monotonic()
        deadline = start + wait
        iv_deadline = min(deadline, start + 1)
        while True:
            now = time.monotonic()
            iv = getattr(ticker, "impliedVolatility", None)
            iv = float(str(iv)) if iv is not None and valid_iv(iv) else None
            midpoint = check.bid_ask_mid(ticker)
            if midpoint is not None and midpoint > 0:
                if iv is not None or now >= iv_deadline:
                    return midpoint, ticker.marketDataType, "", iv
            else:
                current = next((value for value in (ticker.markPrice, ticker.last)
                                if check.valid_number(value) and value > 0), None)
                if current is not None and (iv is not None or now >= iv_deadline):
                    return current, ticker.marketDataType, "spot uses mark or last price", iv
            if now >= deadline:
                close = ticker.close
                if check.valid_number(close) and close > 0:
                    return close, ticker.marketDataType, "spot uses prior close", iv
                return None, ticker.marketDataType, "", iv
            ib.sleep(min(0.25, deadline - now))
    finally:
        ib.cancelMktData(underlying)


def option_quote(contract, ticker):
    midpoint = check.bid_ask_mid(ticker)
    if midpoint is None or ticker.bid <= 0:
        return None
    greeks = check.available_greeks(ticker)
    delta = getattr(greeks, "delta", None)
    sources = (greeks, *(getattr(ticker, name, None) for name in ("modelGreeks", "lastGreeks", "bidGreeks", "askGreeks")))
    iv = next((float(value) for source in sources
               if (value := getattr(source, "impliedVol", None)) is not None and valid_iv(value)), None)
    return OptionQuote(contract, float(delta) if delta is not None else None, iv,
                       ticker.bid, ticker.ask, ticker.marketDataType)


def quote_options(ib, contracts, wait, progress, expiry, frozen=False):
    feed = "frozen option quotes" if frozen else "option quotes"
    timeout = progress.start(f"{expiry} waiting for {feed} on {len(contracts)} contracts", wait)
    subscriptions = []
    try:
        for contract in contracts:
            subscriptions.append((contract, ib.reqMktData(contract, "", False, False)))
        deadline = min(progress.deadline, time.monotonic() + timeout)
        greeks_deadline = None
        while True:
            quotes = [quote for contract, ticker in subscriptions
                      if (quote := option_quote(contract, ticker)) is not None]
            now = time.monotonic()
            if len(quotes) == len(subscriptions):
                if all(quote.delta is not None and quote.iv is not None for quote in quotes):
                    break
                if greeks_deadline is None:
                    greeks_deadline = min(deadline, now + 0.5)
            remaining = (greeks_deadline if greeks_deadline is not None else deadline) - now
            if remaining <= 0:
                break
            ib.sleep(min(0.25, remaining))
        return {quote.contract.right: quote for quote in quotes}
    finally:
        for contract, _ in subscriptions:
            ib.cancelMktData(contract)


def expiry_definitions(ib, underlying, first, last, preferred_exchange):
    chains = ib.reqSecDefOptParams(underlying.symbol, "", underlying.secType, underlying.conId)
    by_expiry = defaultdict(dict)
    for chain in chains:
        if not (chain.tradingClass and check.valid_number(chain.multiplier) and float(chain.multiplier) > 0):
            continue
        key = (chain.tradingClass, chain.multiplier)
        for raw_expiry in chain.expirations:
            expiry = check.parse_expiry(raw_expiry)
            if first <= expiry <= last:
                definitions = by_expiry[expiry]
                if key not in definitions or chain.exchange == preferred_exchange:
                    definitions[key] = chain
    return by_expiry


def implied_move_pair(ib, underlying, expiry, definitions, spot, iv, dte, target_delta, limit, progress):
    # Invert Black-Scholes delta with zero carry, using underlying IV as a proxy for expiry IV.
    move = iv * math.sqrt(dte / 365)
    center = math.log(spot) + 0.5 * move ** 2
    offset = NormalDist().inv_cdf(target_delta) * move
    log_targets = {"P": center + offset, "C": center - offset}
    rankings = []
    for (trading_class, multiplier), chain in definitions.items():
        sides = {"P": [], "C": []}
        for strike in chain.strikes:
            if not math.isfinite(strike) or strike <= 0 or strike == spot:
                continue
            right = "P" if strike < spot else "C"
            sides[right].append((abs(math.log(strike) - log_targets[right]), strike))
        if sides["P"] and sides["C"]:
            sides = {right: sorted(strikes)[:limit] for right, strikes in sides.items()}
            distance = sides["P"][0][0] + sides["C"][0][0]
            rankings.append((distance, trading_class, multiplier, chain.exchange, sides))

    for _, trading_class, multiplier, exchange, sides in sorted(rankings):
        candidates = {
            right: [check.Option(underlying.symbol, expiry.strftime("%Y%m%d"), strike, right, exchange,
                                 multiplier=multiplier, currency=underlying.currency, tradingClass=trading_class)
                    for _, strike in strikes]
            for right, strikes in sides.items()
        }
        pair = {}
        # Strike metadata can list strikes that aren't available for this expiry.
        # Qualify the nearest candidates first and only look up alternatives for missing legs.
        for start, stop in ((0, 1), (1, limit)):
            contracts = [contract for right, choices in candidates.items() if right not in pair
                         for contract in choices[start:stop]]
            if not contracts:
                break
            progress.start(f"{expiry} qualifying {len(contracts)} {trading_class} contracts near the implied move")
            for contract in ib.qualifyContracts(*contracts):
                if contract.conId:
                    pair.setdefault(contract.right, contract)
            if "P" in pair and "C" in pair:
                return pair
    return None


def reg_t_margin(spot, put, call):
    """Standalone end-of-day stock-option estimate using IBKR's published formula."""
    put_otm = max(0, spot - put.contract.strike)
    call_otm = max(0, call.contract.strike - spot)
    put_risk = max(0.20 * spot - put_otm, 0.10 * put.contract.strike)
    call_risk = max(0.20 * spot - call_otm, 0.10 * spot)
    return (max(put_risk, call_risk) + put.midpoint + call.midpoint) * float(put.contract.multiplier)


def underlying_iv_history(ib, underlying, progress, duration="30 D"):
    timeout = progress.start(f"requesting IV history ({duration})")
    start = time.monotonic()
    # Let ib_insync cancel the historical request before its outer sync wait ends.
    ib.RequestTimeout = timeout + 1
    raise_request_errors = ib.RaiseRequestErrors
    ib.RaiseRequestErrors = True
    try:
        bars = ib.reqHistoricalData(underlying, endDateTime="", durationStr=duration, barSizeSetting="1 day",
                                   whatToShow="OPTION_IMPLIED_VOLATILITY", useRTH=True, timeout=timeout)
    finally:
        ib.RaiseRequestErrors = raise_request_errors
    progress.check_time()
    if not bars and time.monotonic() - start >= timeout:
        raise TimeoutError("IBKR did not return IV history")
    return [float(bar.close) for bar in sorted(bars, key=lambda bar: bar.date) if valid_iv(bar.close)]


def scan_instrument(ib, underlying, today, args, progress, *, iv_history_duration="30 D"):
    wait = progress.start("waiting for stock spot and 30-day IV", args.quote_wait)
    spot, stock_data_status, spot_note, current_iv = stock_spot(ib, underlying, wait)
    progress.check_time()
    if spot is None:
        raise ScanSkipped("IBKR returned no usable stock price")
    target = today + timedelta(days=args.dte)
    window = timedelta(days=args.dte_window)
    progress.start("requesting option strike and expiry metadata")
    definitions = expiry_definitions(ib, underlying, max(target - window, today + timedelta(days=1)), target + window,
                                    args.exchange)
    if not definitions:
        raise ScanSkipped("no listed expiration in the DTE window")
    progress.report(f"found {len(definitions)} expirations in the DTE window")
    daily_iv = current_iv is None
    history = underlying_iv_history(ib, underlying, progress, iv_history_duration) if daily_iv else []
    if daily_iv and not history:
        raise ScanSkipped("IBKR returned no current or daily underlying IV")
    strike_iv = history[-1] if daily_iv else current_iv
    for expiry in sorted(definitions, key=lambda expiry: (abs((expiry - target).days), expiry)):
        pair = implied_move_pair(ib, underlying, expiry, definitions[expiry], spot, strike_iv,
                                 (expiry - today).days, args.delta, args.strikes_per_side, progress)
        if pair:
            break
    else:
        raise ScanSkipped("no listed put and call near the implied move in the DTE window")

    quotes = {}
    try:
        quotes = quote_options(ib, list(pair.values()), args.quote_wait, progress, expiry)
        missing = [contract for right, contract in pair.items() if right not in quotes]
        if missing and args.market_data_type == 4:
            ib.reqMarketDataType(2)
            try:
                quotes.update(quote_options(ib, missing, args.quote_wait, progress, expiry, frozen=True))
            finally:
                ib.reqMarketDataType(args.market_data_type)
    except (TimeoutError, RequestError) as exc:
        progress.report(f"option quote request incomplete ({exc})")

    if not daily_iv:
        try:
            history = underlying_iv_history(ib, underlying, progress, iv_history_duration)
        except (TimeoutError, RequestError) as exc:
            progress.report(f"IV history request incomplete ({exc})")
    rank = "-"
    if history:
        low, high = min(history), max(history)
        if high > low:
            rank = f"{max(0.0, min(1.0, (strike_iv - low) / (high - low))):.1%}"

    put, call = quotes.get("P"), quotes.get("C")
    premium = margin = max_return = "-"
    if put is not None and call is not None:
        credit = (put.midpoint + call.midpoint) * float(put.contract.multiplier)
        estimate = reg_t_margin(spot, put, call)
        premium, margin, max_return = f"{credit:,.2f} USD", f"{estimate:,.2f} USD", f"{credit / estimate:.2%}"

    statuses = {stock_data_status, *(quote.data_status for quote in quotes.values())}
    notes = sorted(QUOTE_LABELS[status] for status in statuses if status in QUOTE_LABELS)
    if spot_note:
        notes.append(spot_note)
    if daily_iv:
        notes.append("strikes use latest daily IV")
    if len(quotes) < 2:
        notes.append("incomplete option quotes")

    legs = []
    for right in ("P", "C"):
        quote = quotes.get(right)
        strike = f"{pair[right].strike:g}"
        if quote is not None and quote.delta is not None:
            strike += f" ({quote.delta:+.3f})"
        legs.extend((strike, f"{quote.iv:.1%}" if quote is not None and quote.iv is not None else "-"))
    return (
        f"{spot:,.2f} USD", rank, expiry.isoformat(), str((expiry - today).days),
        *legs, premium, margin, max_return, ", ".join(notes) or "-",
    )


def print_rules(subject, args, *, ruleset):
    min_dte = max(1, args.dte - args.dte_window)
    max_dte = args.dte + args.dte_window
    check.print_block("RULES", [
        f"Short-strangle entry scan for {subject}",
        f"Ruleset: {ruleset}",
        f"Expiration: target {args.dte} DTE, trying the closest listed expiry first within {min_dte}-{max_dte} DTE",
        "Pair: one out-of-the-money put and call sharing an expiry and trading class",
        f"Strikes: target |delta| {args.delta:g} using 30-day underlying IV, with the latest daily IV as a fallback",
        f"Strike qualification: try up to {args.strikes_per_side} nearby strikes per side",
    ])
    sys.stdout.flush()


def print_table(rows, *, iv_rank_label="IV Rank 30d"):
    header = ("Ticker", "Spot", iv_rank_label, "Expiry", "DTE", "Put strike (delta)", "Put IV", "Call strike (delta)", "Call IV",
              "Mid premium", "Est. margin", "Max return", "Notes")
    widths = [max(map(len, column)) for column in zip(header, *rows)]
    print("  ".join(value.ljust(width) for value, width in zip(header, widths)).rstrip())
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def load_entry_targets(path):
    label = str(path)
    if path.suffix.lower() == ".json":
        ruleset = rules.load_ruleset(path)
        parameters = ruleset["parameters"]
        if name := ruleset.get("name"):
            label = f"{name} ({path})"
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
    return int(dte), delta, label


def apply_entry_targets(args):
    dte, delta, label = DEFAULT_DTE, DEFAULT_DELTA, "built-in defaults"
    if args.ruleset is not None:
        dte, delta, label = load_entry_targets(args.ruleset.expanduser())
    if args.dte is None:
        args.dte = dte
    if args.delta is None:
        args.delta = delta
    return label


def add_scan_arguments(parser, *, default_ruleset=None):
    parser.add_argument("--ruleset", type=Path, default=default_ruleset,
                        help="CSV or JSON ruleset supplying the entry DTE and delta")
    parser.add_argument("--host", default=check.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=check.DEFAULT_PORT)
    parser.add_argument("--client-id", type=int, default=preferred_client_id("IB_WATCHLIST_CLIENT_ID"))
    parser.add_argument("--exchange", default=check.DEFAULT_EXCHANGE, help="Preferred option exchange")
    parser.add_argument("--stock-exchange", default=check.DEFAULT_STOCK_EXCHANGE)
    parser.add_argument("--currency", default=check.DEFAULT_CURRENCY, help="Currency for rows without a contract ID")
    parser.add_argument("--market-data-type", type=int, choices=(1, 2, 3, 4), default=check.DEFAULT_MARKET_DATA_TYPE)
    parser.add_argument("--dte", type=int, help="Target calendar days to expiration")
    parser.add_argument("--dte-window", type=int, default=14,
                        help="Allowed days on either side of the target (default %(default)s)")
    parser.add_argument("--delta", type=float, help="Model delta used to place the strikes")
    parser.add_argument("--delta-tolerance", type=float, help="Deprecated. Quoted delta is informational.")
    parser.add_argument("--strikes-per-side", type=int, default=4, help="Nearby strikes to try per side when qualifying the pair")
    parser.add_argument("--quote-wait", type=float, default=check.DEFAULT_WAIT, help="Seconds to collect fields per quote batch")
    parser.add_argument("--ticker-timeout", type=float, default=60, help="Maximum scan time per ticker in seconds (default 60)")


def validate_scan_arguments(parser, args):
    if not (1 <= args.port <= 65535 and args.client_id > 0 and 0 < args.dte <= 730 and 0 <= args.dte_window <= 365
            and 0 < args.delta < 1 and args.strikes_per_side > 0
            and math.isfinite(args.quote_wait) and args.quote_wait >= 0.5
            and math.isfinite(args.ticker_timeout) and args.ticker_timeout >= 0.5):
        parser.error("Check the port, client ID, DTE and delta targets, strike count, and wait limits (at least 0.5 seconds).")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--list-watchlists", action="store_true", help="List local TWS watchlist exports")
    selection.add_argument("--watchlist", help="Export filename, name in the watchlists directory, or full path")
    parser.add_argument("--watchlists-dir", type=Path, default=DEFAULT_WATCHLIST_DIR, help="Directory containing TWS exports")
    add_scan_arguments(parser, default_ruleset=rules.DEFAULT_RULESET_PATH)
    parser.set_defaults(dte_window=18)
    args = parser.parse_args(argv)

    try:
        directory = args.watchlists_dir.expanduser()
        exports = watchlist_files(directory)
        if args.list_watchlists or args.watchlist is None:
            if not exports:
                raise ValueError(f"No watchlist exports found in {directory}. In TWS use Import/Export > "
                                 "Export Financial Instruments, then pass the exported file with --watchlist.")
            for path in exports:
                print(f"{path.stem}\t{path}")
            if args.list_watchlists:
                return 0
        selection = args.watchlist if args.watchlist is not None else input("Watchlist name or file: ").strip()
        path = select_watchlist(selection, exports)
        entries = read_watchlist(path)
        if not entries:
            raise ValueError(f"No ticker rows found in {path}. Use a TWS .csv or .txt export.")
        entries = [entry for entry in entries if entry.conid or entry.sec_type == "STK"]
        if not entries:
            print("No stock entries found.")
            return 0
        ruleset_label = apply_entry_targets(args)
        validate_scan_arguments(parser, args)
        print_rules(f"watchlist {path.stem}", args, ruleset=ruleset_label)
        report(f"{path.name} | {len(entries)} eligible watchlist entries, up to {args.ticker_timeout:g}s per ticker")
        ib = connect_with_progress(args)
        try:
            today = date.today()
            rows = []
            seen = set()
            for entry in entries:
                progress = TickerScan(ib, entry.symbol, args.ticker_timeout)
                try:
                    underlying = resolve_stock(ib, entry, args, progress)
                    if underlying.conId in seen:
                        continue
                    seen.add(underlying.conId)
                    values = scan_instrument(ib, underlying, today, args, progress)
                    rows.append((underlying.symbol, *values))
                    progress.report("complete")
                except TimeoutError as exc:
                    reason = f" ({exc})" if str(exc) else ""
                    progress.report(f"timed out while {progress.step}{reason}; skipped")
                except ScanSkipped as exc:
                    progress.report(f"skipped: {exc}")
                except (ValueError, RequestError) as exc:
                    progress.report(f"{progress.step} failed: {exc}; skipped")
        finally:
            ib.disconnect()
        print(f"\n{path.stem} | One short contract per leg | {today.isoformat()}\n")
        if rows:
            print_table(rows)
            print("\nMax return = midpoint premium / estimated standalone Reg T margin, before fees and slippage.")
        else:
            print("No short strangles found.")
        return 0
    except (ValueError, RuntimeError, OSError, EOFError, csv.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    logging.getLogger("ib_insync").setLevel(logging.CRITICAL)
    raise SystemExit(main())
