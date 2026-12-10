"""Screen a TWS watchlist export for short strangles using the IBKR socket API."""

import argparse
import csv
import math
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from ib_insync import Contract

import short_strangle_spot_check as check


DEFAULT_WATCHLIST_DIR = Path(__file__).resolve().parent / "data" / "watchlists"
QUOTE_LABELS = {2: "frozen", 3: "delayed", 4: "frozen delayed"}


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
        return None, "Requires a stock or ETF underlying"
    if len(qualified) != 1:
        return None, "Could not uniquely resolve the contract in TWS"
    underlying = qualified[0]
    if underlying.secType != "STK":
        return None, "Requires a stock or ETF underlying"
    if not entry.conid:
        underlying.exchange = args.stock_exchange
    return underlying, ""


def stock_spot(ib, underlying, wait):
    ticker = ib.reqMktData(underlying, "221", False, False)
    try:
        deadline = time.monotonic() + wait
        while True:
            midpoint = check.bid_ask_mid(ticker)
            if midpoint is not None and midpoint > 0:
                return midpoint, ticker.marketDataType, ""
            current = next((value for value in (ticker.markPrice, ticker.last)
                            if check.valid_number(value) and value > 0), None)
            if current is not None:
                return current, ticker.marketDataType, "spot uses mark or last price"
            if time.monotonic() >= deadline:
                close = ticker.close
                if check.valid_number(close) and close > 0:
                    return close, ticker.marketDataType, "spot uses prior close"
                return None, ticker.marketDataType, ""
            ib.sleep(0.25)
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
    return OptionQuote(contract, delta, ticker.bid, ticker.ask, ticker.marketDataType)


def quote_options(ib, contracts, wait):
    quotes = []
    for start in range(0, len(contracts), check.CHAIN_QUOTE_BATCH_SIZE):
        subscriptions = []
        try:
            for contract in contracts[start:start + check.CHAIN_QUOTE_BATCH_SIZE]:
                subscriptions.append((contract, ib.reqMktData(contract, "", False, False)))
            deadline = time.monotonic() + wait
            while True:
                batch = [option_quote(contract, ticker) for contract, ticker in subscriptions]
                if all(batch) or time.monotonic() >= deadline:
                    quotes.extend(quote for quote in batch if quote is not None)
                    break
                ib.sleep(0.25)
        finally:
            for contract, _ in subscriptions:
                ib.cancelMktData(contract)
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
                exchanges = by_expiry[expiry]
                if key not in exchanges or chain.exchange == preferred_exchange:
                    exchanges[key] = chain.exchange
    return by_expiry


def candidate_contracts(ib, underlying, expiry, definitions, spot, limit):
    contracts = {}
    for (trading_class, multiplier), exchange in definitions.items():
        # Query one expiry and trading class so only actually listed strikes are quoted.
        template = check.Option(underlying.symbol, expiry.strftime("%Y%m%d"), 0, "", exchange,
                                multiplier=multiplier, currency=underlying.currency, tradingClass=trading_class)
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


def reg_t_margin(spot, put, call):
    """Standalone end-of-day stock-option estimate using IBKR's published formula."""
    put_otm = max(0, spot - put.contract.strike)
    call_otm = max(0, call.contract.strike - spot)
    put_risk = max(0.20 * spot - put_otm, 0.10 * put.contract.strike)
    call_risk = max(0.20 * spot - call_otm, 0.10 * spot)
    return (max(put_risk, call_risk) + put.midpoint + call.midpoint) * float(put.contract.multiplier)


def scan_instrument(ib, underlying, today, args):
    spot, stock_data_status, spot_note = stock_spot(ib, underlying, args.quote_wait)
    if spot is None:
        return None, "Underlying quote unavailable"
    target = today + timedelta(days=args.dte)
    window = timedelta(days=args.dte_window)
    definitions = expiry_definitions(ib, underlying, max(target - window, today + timedelta(days=1)), target + window,
                                    args.exchange)
    if not definitions:
        return None, "No listed option expiration in the DTE window"
    best = None
    had_contracts = had_quotes = False
    for expiry in sorted(definitions, key=lambda expiry: (abs((expiry - target).days), expiry)):
        distance = abs((expiry - target).days)
        if best and distance > best[0]:
            break
        contracts = candidate_contracts(ib, underlying, expiry, definitions[expiry], spot, args.strikes_per_side)
        had_contracts |= bool(contracts)
        quotes = quote_options(ib, contracts, args.quote_wait)
        if contracts and not quotes and args.market_data_type == 4:
            # TWS can deliver live ticks for entitled contracts in mode 4.
            # Try the last frozen book when the live option book is empty.
            ib.reqMarketDataType(2)
            try:
                quotes = quote_options(ib, contracts, args.quote_wait)
            finally:
                ib.reqMarketDataType(args.market_data_type)
        had_quotes |= bool(quotes)
        pair = select_strangle(quotes, args.delta, args.delta_tolerance)
        if pair:
            score = (distance, *pair_score(pair, args.delta))
            if best is None or score < best:
                best, selected_expiry, selected_pair = score, expiry, pair
    if best is None:
        if not had_contracts:
            return None, "No matching option contracts in the DTE window"
        if not had_quotes:
            return None, "Option bid/ask or delta unavailable"
        return None, "No quoted same-expiry pair within the delta window"
    put, call = selected_pair
    currency = underlying.currency
    premium = (put.midpoint + call.midpoint) * float(put.contract.multiplier)
    margin = reg_t_margin(spot, put, call) if currency == "USD" else None
    notes = sorted({QUOTE_LABELS[status] for status in (put.data_status, call.data_status, stock_data_status)
                    if status in QUOTE_LABELS})
    if spot_note:
        notes.append(spot_note)
    if margin is None:
        notes.append("Reg T estimate is available for USD stock options")
    return (
        selected_expiry.isoformat(), str((selected_expiry - today).days),
        f"{put.contract.strike:g} ({put.delta:+.3f})", f"{call.contract.strike:g} ({call.delta:+.3f})",
        f"{premium:,.2f} {currency}", f"{margin:,.2f} {currency}" if margin else "-",
        f"{premium / margin:.2%}" if margin else "-",
    ), ", ".join(notes) or "-"


def print_table(rows):
    header = ("Ticker", "Expiry", "DTE", "Put strike (delta)", "Call strike (delta)",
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
    parser.add_argument("--strikes-per-side", type=int, default=24, help="Closest OTM strikes to check per side and expiry")
    parser.add_argument("--quote-wait", type=float, default=check.DEFAULT_WAIT, help="Seconds to collect fields per quote batch")
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535 and args.client_id > 0 and 0 < args.dte <= 730 and 0 <= args.dte_window <= 365
            and 0 < args.delta < 1 and 0 <= args.delta_tolerance < 1 and args.strikes_per_side > 0
            and math.isfinite(args.quote_wait) and args.quote_wait >= 0.5):
        parser.error("Check the port, client ID, DTE and delta targets, strike count, and quote wait (at least 0.5 seconds).")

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
        try:
            ib = connect(args)
        except Exception as exc:
            raise RuntimeError(f"Could not connect to TWS or IB Gateway at {args.host}:{args.port} "
                               f"(client ID {args.client_id}). {exc}") from exc
        try:
            today = date.today()
            rows = []
            seen = set()
            for entry in entries:
                print(f"Scanning {entry.symbol}...", file=sys.stderr)
                ticker = entry.symbol
                try:
                    underlying, note = resolve_underlying(ib, entry, args)
                    values = None
                    if underlying is not None:
                        if underlying.conId in seen:
                            continue
                        seen.add(underlying.conId)
                        ticker = underlying.symbol
                        values, note = scan_instrument(ib, underlying, today, args)
                except (ValueError, TimeoutError) as exc:
                    values, note = None, str(exc) or "IBKR request timed out"
                rows.append((ticker, *(values or ("-",) * 7), note))
        finally:
            ib.disconnect()
        print(f"\n{path.stem} | One short contract per leg | {today.isoformat()}\n")
        print_table(rows)
        print("\nMax return = midpoint premium / estimated standalone Reg T margin, before fees and slippage.")
        return 0
    except (ValueError, RuntimeError, OSError, EOFError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
