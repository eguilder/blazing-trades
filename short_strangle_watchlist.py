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

# The spot-check module sets up the event loop needed when ib_insync imports on Python 3.14.
import short_strangle_spot_check as check
from ib_insync import Contract, RequestError  # noqa: E402


DEFAULT_WATCHLIST_DIR = Path(__file__).resolve().parent / "data" / "watchlists"
INITIAL_STRIKES_PER_SIDE = 4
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
    delta: float
    iv: float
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
        entries = []
        for row in csv.reader(stream):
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
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8, readonly=True)
        ib.reqMarketDataType(args.market_data_type)
    except Exception:
        ib.disconnect()
        raise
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
            iv = float(iv) if valid_iv(iv) else None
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
    greeks = check.available_greeks(ticker)
    if midpoint is None or ticker.bid <= 0 or greeks is None:
        return None
    delta = float(greeks.delta)
    if not 0 < (-delta if contract.right == "P" else delta) <= 1:
        return None
    sources = (greeks, *(getattr(ticker, name, None) for name in ("modelGreeks", "lastGreeks", "bidGreeks", "askGreeks")))
    iv = next((float(value) for source in sources if valid_iv(value := getattr(source, "impliedVol", None))), None)
    if iv is None:
        return None
    return OptionQuote(contract, delta, iv, ticker.bid, ticker.ask, ticker.marketDataType)


def quote_options(ib, contracts, wait, progress, expiry, frozen=False):
    quotes = []
    for start in range(0, len(contracts), check.CHAIN_QUOTE_BATCH_SIZE):
        batch_contracts = contracts[start:start + check.CHAIN_QUOTE_BATCH_SIZE]
        feed = "frozen option quotes" if frozen else "option quotes"
        timeout = progress.start(f"{expiry} waiting for {feed} on {len(batch_contracts)} contracts", wait)
        subscriptions = []
        try:
            for contract in batch_contracts:
                subscriptions.append((contract, ib.reqMktData(contract, "", False, False)))
            deadline = min(progress.deadline, time.monotonic() + timeout)
            while True:
                batch = [option_quote(contract, ticker) for contract, ticker in subscriptions]
                remaining = deadline - time.monotonic()
                if all(batch) or remaining <= 0:
                    quotes.extend(quote for quote in batch if quote is not None)
                    break
                ib.sleep(min(0.25, remaining))
        finally:
            for contract, _ in subscriptions:
                ib.cancelMktData(contract)
        progress.check_time()
    return quotes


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


def implied_move_contracts(ib, underlying, expiry, definitions, spot, iv, dte, target_delta, limit, progress):
    if iv is None:
        return []

    # Invert Black-Scholes delta with zero carry and use 30-day IV as a proxy for expiry IV.
    # Rank in log-strike space so even extreme volatilities need no exponentiation.
    move = iv * math.sqrt(dte / 365)
    center = math.log(spot) + 0.5 * move ** 2
    delta_offset = NormalDist().inv_cdf(target_delta) * move
    log_targets = {"P": center + delta_offset, "C": center - delta_offset}
    candidates = {"P": [], "C": []}
    for (trading_class, multiplier), chain in definitions.items():
        for strike in chain.strikes:
            if not math.isfinite(strike) or strike <= 0 or strike == spot:
                continue
            right = "P" if strike < spot else "C"
            distance = abs(math.log(strike) - log_targets[right])
            candidates[right].append((distance, strike, trading_class, multiplier, chain.exchange))

    contracts = [check.Option(underlying.symbol, expiry.strftime("%Y%m%d"), strike, right, exchange,
                              multiplier=multiplier, currency=underlying.currency, tradingClass=trading_class)
                 for right, strikes in candidates.items()
                 for _, strike, trading_class, multiplier, exchange in sorted(strikes)[:limit]]
    if not contracts:
        return []
    # The metadata lists are independent, so some strikes may not exist at this expiry.
    progress.start(f"{expiry} qualifying {len(contracts)} contracts near the implied move")
    return [contract for contract in ib.qualifyContracts(*contracts) if contract.conId]


def candidate_contracts(ib, underlying, expiry, definitions, spot, limit, progress):
    contracts = {}
    for (trading_class, multiplier), chain in definitions.items():
        exchange = chain.exchange
        # Query one expiry and trading class so only actually listed strikes are quoted.
        template = check.Option(underlying.symbol, expiry.strftime("%Y%m%d"), 0, "", exchange,
                                multiplier=multiplier, currency=underlying.currency, tradingClass=trading_class)
        progress.start(f"{expiry} looking up {trading_class} contracts")
        for detail in ib.reqContractDetails(template):
            contract = detail.contract
            if (contract.conId and check.parse_expiry(contract.lastTradeDateOrContractMonth) == expiry
                    and contract.currency == underlying.currency and contract.tradingClass == trading_class
                    and contract.multiplier == multiplier):
                contract.exchange = exchange
                contracts[contract.conId] = contract
    puts = sorted((c for c in contracts.values() if c.right == "P" and 0 < c.strike < spot),
                  key=lambda contract: (-contract.strike, contract.conId))
    calls = sorted((c for c in contracts.values() if c.right == "C" and c.strike > spot),
                   key=lambda contract: (contract.strike, contract.conId))
    return puts[:limit] + calls[:limit]


def pair_score(pair, target_delta):
    return (sum(abs(abs(quote.delta) - target_delta) for quote in pair),
            sum(quote.ask - quote.bid for quote in pair),
            pair[0].contract.conId, pair[1].contract.conId)


def select_strangle(quotes, target_delta, tolerance):
    groups = defaultdict(lambda: {"P": [], "C": []})
    for quote in quotes:
        contract = quote.contract
        if abs(abs(quote.delta) - target_delta) <= tolerance:
            key = (contract.lastTradeDateOrContractMonth, contract.tradingClass, contract.multiplier)
            groups[key][contract.right].append(quote)
    pairs = []
    for sides in groups.values():
        if sides["P"] and sides["C"]:
            def leg_score(quote):
                return abs(abs(quote.delta) - target_delta), quote.ask - quote.bid, quote.contract.conId

            pairs.append(tuple(min(sides[right], key=leg_score) for right in ("P", "C")))
    return min(pairs, key=lambda pair: pair_score(pair, target_delta), default=None)


def scan_expiry(ib, underlying, expiry, definitions, spot, iv, dte, args, progress):
    live_quotes = []
    frozen_quotes = []
    quoted_ids = set()
    for narrow in (True, False):
        if narrow:
            contracts = implied_move_contracts(ib, underlying, expiry, definitions, spot, iv, dte, args.delta,
                                               min(INITIAL_STRIKES_PER_SIDE, args.strikes_per_side), progress)
        else:
            contracts = candidate_contracts(ib, underlying, expiry, definitions, spot, args.strikes_per_side, progress)

        contracts = [contract for contract in contracts if contract.conId not in quoted_ids]
        if not contracts:
            continue
        quoted_ids.update(contract.conId for contract in contracts)
        live_quotes.extend(quote_options(ib, contracts, args.quote_wait, progress, expiry))
        if not live_quotes and args.market_data_type == 4:
            # TWS can deliver live ticks for entitled contracts in mode 4.
            # Try the last frozen book when the live option book is empty.
            ib.reqMarketDataType(2)
            try:
                frozen_quotes.extend(quote_options(ib, contracts, args.quote_wait, progress, expiry, frozen=True))
            finally:
                ib.reqMarketDataType(args.market_data_type)
        quotes = live_quotes or frozen_quotes
        progress.report(f"{expiry} received {len(quotes)} usable option quotes out of {len(quoted_ids)} contracts")
        pair = select_strangle(quotes, args.delta, args.delta_tolerance)
        if pair:
            return pair, True
    return None, bool(live_quotes or frozen_quotes)


def reg_t_margin(spot, put, call):
    """Standalone end-of-day stock-option estimate using IBKR's published formula."""
    put_otm = max(0, spot - put.contract.strike)
    call_otm = max(0, call.contract.strike - spot)
    put_risk = max(0.20 * spot - put_otm, 0.10 * put.contract.strike)
    call_risk = max(0.20 * spot - call_otm, 0.10 * spot)
    return (max(put_risk, call_risk) + put.midpoint + call.midpoint) * float(put.contract.multiplier)


def underlying_iv_rank(ib, underlying, current_iv, progress):
    timeout = progress.start("requesting 52-week IV history")
    start = time.monotonic()
    # Let ib_insync cancel the historical request before its outer sync wait ends.
    ib.RequestTimeout = timeout + 1
    raise_request_errors = ib.RaiseRequestErrors
    ib.RaiseRequestErrors = True
    try:
        bars = ib.reqHistoricalData(underlying, endDateTime="", durationStr="52 W", barSizeSetting="1 day",
                                   whatToShow="OPTION_IMPLIED_VOLATILITY", useRTH=True, timeout=timeout)
    finally:
        ib.RaiseRequestErrors = raise_request_errors
    progress.check_time()
    if not bars and time.monotonic() - start >= timeout:
        raise TimeoutError("IBKR did not return IV history")
    closes = [float(bar.close) for bar in sorted(bars, key=lambda bar: bar.date) if valid_iv(bar.close)]
    if not closes:
        return None, False
    low, high = min(closes), max(closes)
    if high == low:
        return None, False
    value = closes[-1] if current_iv is None else current_iv
    return max(0.0, min(1.0, (value - low) / (high - low))), current_iv is None


def scan_instrument(ib, underlying, today, args, progress):
    wait = progress.start("waiting for stock spot and 30-day IV", args.quote_wait)
    spot, stock_data_status, spot_note, current_iv = stock_spot(ib, underlying, wait)
    progress.check_time()
    if spot is None:
        raise ScanSkipped("IBKR returned no usable stock price")
    target = today + timedelta(days=args.dte)
    window = timedelta(days=args.dte_window)
    progress.start("requesting the option chain")
    definitions = expiry_definitions(ib, underlying, max(target - window, today + timedelta(days=1)), target + window,
                                    args.exchange)
    if not definitions:
        raise ScanSkipped("no listed expiration in the DTE window")
    progress.report(f"found {len(definitions)} expirations in the DTE window")
    best = None
    had_quotes = False
    for expiry in sorted(definitions, key=lambda expiry: (abs((expiry - target).days), expiry)):
        distance = abs((expiry - target).days)
        if best and distance > best[0]:
            break
        pair, has_quotes = scan_expiry(ib, underlying, expiry, definitions[expiry], spot, current_iv,
                                       (expiry - today).days, args, progress)
        had_quotes |= has_quotes
        if pair:
            score = (distance, *pair_score(pair, args.delta))
            if best is None or score < best:
                best, selected_expiry, selected_pair = score, expiry, pair
    if best is None:
        progress.check_time()
        if had_quotes:
            raise ScanSkipped("no quoted put and call in the same expiry and delta range")
        raise ScanSkipped("no contracts with usable bid/ask, delta and IV in the DTE window")
    put, call = selected_pair
    rank, uses_daily_iv = underlying_iv_rank(ib, underlying, current_iv, progress)
    if rank is None:
        raise ScanSkipped("insufficient IBKR IV history to calculate a 52-week rank")
    premium = (put.midpoint + call.midpoint) * float(put.contract.multiplier)
    margin = reg_t_margin(spot, put, call)
    notes = sorted({QUOTE_LABELS[status] for status in (put.data_status, call.data_status, stock_data_status)
                    if status in QUOTE_LABELS})
    if spot_note:
        notes.append(spot_note)
    if uses_daily_iv:
        notes.append("rank uses latest daily IV")
    return (
        f"{spot:,.2f} USD", f"{rank:.1%}", selected_expiry.isoformat(), str((selected_expiry - today).days),
        f"{put.contract.strike:g} ({put.delta:+.3f})", f"{put.iv:.1%}",
        f"{call.contract.strike:g} ({call.delta:+.3f})", f"{call.iv:.1%}",
        f"{premium:,.2f} USD", f"{margin:,.2f} USD", f"{premium / margin:.2%}", ", ".join(notes) or "-",
    )


def print_table(rows):
    header = ("Ticker", "Spot", "IV rank (52w)", "Expiry", "DTE", "Put strike (delta)", "Put IV", "Call strike (delta)", "Call IV",
              "Mid premium", "Est. margin", "Max return", "Notes")
    widths = [max(map(len, column)) for column in zip(header, *rows)]
    print("  ".join(value.ljust(width) for value, width in zip(header, widths)).rstrip())
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--list-watchlists", action="store_true", help="List local TWS watchlist exports")
    selection.add_argument("--watchlist", help="Export filename, name in the watchlists directory, or full path")
    parser.add_argument("--watchlists-dir", type=Path, default=DEFAULT_WATCHLIST_DIR, help="Directory containing TWS exports")
    parser.add_argument("--host", default=check.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=check.DEFAULT_PORT)
    parser.add_argument("--client-id", type=int, default=int(os.getenv("IB_WATCHLIST_CLIENT_ID", "781")))
    parser.add_argument("--exchange", default=check.DEFAULT_EXCHANGE, help="Preferred option exchange")
    parser.add_argument("--stock-exchange", default=check.DEFAULT_STOCK_EXCHANGE)
    parser.add_argument("--currency", default=check.DEFAULT_CURRENCY, help="Currency for rows without a contract ID")
    parser.add_argument("--market-data-type", type=int, choices=(1, 2, 3, 4), default=check.DEFAULT_MARKET_DATA_TYPE)
    parser.add_argument("--dte", type=int, default=45, help="Target calendar days to expiration")
    parser.add_argument("--dte-window", type=int, default=14, help="Allowed days on either side of the target")
    parser.add_argument("--delta", type=float, default=0.20, help="Target absolute delta per leg")
    parser.add_argument("--delta-tolerance", type=float, default=0.08, help="Maximum absolute delta error per leg")
    parser.add_argument("--strikes-per-side", type=int, default=24, help="Maximum OTM strikes per side in each scan pass")
    parser.add_argument("--quote-wait", type=float, default=check.DEFAULT_WAIT, help="Seconds to collect fields per quote batch")
    parser.add_argument("--ticker-timeout", type=float, default=60, help="Maximum scan time per ticker in seconds (default 60)")
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535 and args.client_id > 0 and 0 < args.dte <= 730 and 0 <= args.dte_window <= 365
            and 0 < args.delta < 1 and 0 <= args.delta_tolerance < 1 and args.strikes_per_side > 0
            and math.isfinite(args.quote_wait) and args.quote_wait >= 0.5
            and math.isfinite(args.ticker_timeout) and args.ticker_timeout >= 0.5):
        parser.error("Check the port, client ID, DTE and delta targets, strike count, and wait limits (at least 0.5 seconds).")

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
        entries = [entry for entry in entries if not entry.exchange or
                   "AMEX" in entry.exchange.upper().replace(":", "/").split("/")]
        if not entries:
            print("No AMEX entries found.")
            return 0
        report(f"{path.name} | {len(entries)} eligible watchlist entries, up to {args.ticker_timeout:g}s per ticker")
        report(f"Connecting to TWS or IB Gateway at {args.host}:{args.port} (client ID {args.client_id})...")
        try:
            ib = connect(args)
        except TimeoutError as exc:
            raise RuntimeError(f"Timed out waiting for TWS or IB Gateway at {args.host}:{args.port} "
                               f"(client ID {args.client_id}).") from exc
        except Exception as exc:
            raise RuntimeError(f"Could not connect to TWS or IB Gateway at {args.host}:{args.port} "
                               f"(client ID {args.client_id}). {exc}") from exc
        report("Connected.")
        try:
            today = date.today()
            rows = []
            seen = set()
            for entry in entries:
                progress = TickerScan(ib, entry.symbol, args.ticker_timeout)
                try:
                    progress.start("resolving stock contract")
                    underlying = resolve_underlying(ib, entry, args)
                    if underlying is None:
                        raise ScanSkipped("no unique stock contract found in TWS")
                    if underlying.currency != "USD":
                        raise ScanSkipped("the margin estimate requires a USD stock contract")
                    if underlying.conId in seen:
                        continue
                    if not entry.exchange and underlying.primaryExchange != "AMEX":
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
        print(f"\n{path.stem} | AMEX | One short contract per leg | {today.isoformat()}\n")
        if rows:
            print_table(rows)
            print("\nMax return = midpoint premium / estimated standalone Reg T margin, before fees and slippage.")
        else:
            print("No complete AMEX strangles found.")
        return 0
    except (ValueError, RuntimeError, OSError, EOFError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    logging.getLogger("ib_insync").setLevel(logging.CRITICAL)
    raise SystemExit(main())
