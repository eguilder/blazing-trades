#!/usr/bin/env python3
"""Download historical IBKR candles or calculate the average daily close.

TWS or IB Gateway must be running with API access enabled.  Intraday requests
are split into chunks that fit IBKR's historical-data duration limits.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import math
import os
import re
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import fmean
from typing import Any

asyncio.set_event_loop(asyncio.new_event_loop())

from ib_insync import IB, Index, Stock  # noqa: E402
from ibkr_connection import connect_with_client_id_retry, preferred_client_id


INDEX_EXCHANGES = {"SPX": "CBOE"}

BAR_SIZE_BY_MINUTES = {
    1: "1 min",
    2: "2 mins",
    3: "3 mins",
    5: "5 mins",
    10: "10 mins",
    15: "15 mins",
    20: "20 mins",
    30: "30 mins",
    60: "1 hour",
    120: "2 hours",
    180: "3 hours",
    240: "4 hours",
    360: "6 hours",
    480: "8 hours",
    1440: "1 day",
}

# Conservative request sizes for the intraday bar sizes accepted by IBKR.
CHUNK_DAYS_BY_MINUTES = {
    1: 1,
    2: 1,
    3: 1,
    5: 7,
    10: 7,
    15: 7,
    20: 7,
    30: 30,
    60: 30,
    120: 30,
    180: 30,
    240: 30,
    360: 30,
    480: 30,
    1440: 365,
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download historical IBKR OHLCV candles for a lookback, a start date, or both.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples\n"
            "  Daily AGQ bars for the most recent year\n"
            r"    py -3 .\ibkr_historical.py AGQ 1y 1d" "\n"
            "  Daily AGQ bars for 1.5 years starting July 1, 2022\n"
            r"    py -3 .\ibkr_historical.py AGQ 1.5y 1d --start-date 2022-07-01" "\n"
            "  Average daily AGQ close for the most recent year\n"
            r"    py -3 .\ibkr_historical.py AGQ 1y 1d --average-close" "\n"
            "  Average daily SPX index close for the most recent three years\n"
            r"    py -3 .\ibkr_historical.py SPX 3y 1d --average-close"
        ),
    )
    parser.add_argument("ticker", help="Stock or index ticker, e.g. AAPL or SPX")
    parser.add_argument(
        "history", nargs="?", metavar="lookback",
        help="Years of data, e.g. 1y or 1.5y (365 days per year, rounded up to whole days). "
             "Ends today unless anchored with --start-date.",
    )
    parser.add_argument(
        "timeframe", metavar="bar_size",
        help="Bar size in minutes (m), hours (h), or days (d), e.g. 5m, 2h, or 1d",
    )
    parser.add_argument(
        "--start-date", type=parse_start_date, metavar="YYYY-MM-DD",
        help="Inclusive UTC start date. Downloads through today if no lookback is given.",
    )
    parser.add_argument("--host", default=os.getenv("IB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("IB_PORT", "7496")))
    parser.add_argument(
        "--client-id", type=int, default=preferred_client_id("IB_HISTORICAL_CLIENT_ID"),
        help="First IBKR client ID to try (default: %(default)s)",
    )
    parser.add_argument("--security-type", choices=("stock", "index"),
                        help="Contract type (default: index for SPX, stock otherwise)")
    parser.add_argument("--exchange", help="Contract exchange (default: CBOE for SPX, SMART for stocks)")
    parser.add_argument("--currency", default=os.getenv("IB_STOCK_CURRENCY", "USD"))
    parser.add_argument(
        "--market-data-type",
        type=int,
        choices=(1, 2, 3, 4),
        default=3,
        help="1 live, 2 frozen, 3 delayed, 4 delayed-frozen (default: 3)",
    )
    parser.add_argument(
        "--what-to-show",
        choices=("TRADES", "MIDPOINT", "BID", "ASK", "ADJUSTED_LAST"),
        default="TRADES",
        help="IBKR historical data series (default: TRADES)",
    )
    parser.add_argument(
        "--include-extended-hours",
        action="store_true",
        help="Include pre-market and after-hours candles (default: regular hours only)",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--output", type=Path, help="CSV path (default: data/<ticker>_<bar_size>.csv, lowercase)")
    output.add_argument("--average-close", action="store_true",
                        help="Print the average daily close and estimated returns from buying one unit per close")
    parser.add_argument(
        "--request-pause",
        type=float,
        default=0.25,
        help="Seconds between requests (default: 0.25)",
    )
    args = parser.parse_intermixed_args()
    if args.history is None and args.start_date is None:
        parser.error("specify a lookback, --start-date, or both")
    if args.start_date is not None and args.start_date > datetime.now(timezone.utc).date():
        parser.error("--start-date cannot be in the future")
    try:
        args.years = parse_history(args.history) if args.history is not None else None
        args.timeframe_minutes = parse_timeframe(args.timeframe)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    if args.timeframe_minutes not in BAR_SIZE_BY_MINUTES:
        allowed = ", ".join(str(value) for value in BAR_SIZE_BY_MINUTES)
        parser.error(
            "timeframe must use a supported interval; equivalent minute values "
            f"are: {allowed}"
        )
    if args.request_pause < 0:
        parser.error("--request-pause cannot be negative")
    if args.average_close and args.timeframe_minutes != 1440:
        parser.error("--average-close requires daily bars (1d)")
    args.ticker = args.ticker.upper()
    known_index_exchange = INDEX_EXCHANGES.get(args.ticker)
    if args.security_type is None:
        args.security_type = "index" if known_index_exchange else "stock"
    if args.exchange is None:
        if args.security_type == "index":
            args.exchange = known_index_exchange
            if args.exchange is None:
                parser.error("--exchange is required for this index")
        else:
            args.exchange = os.getenv("IB_STOCK_EXCHANGE", "SMART")
    if args.output is None and not args.average_close:
        args.output = Path("data") / f"{args.ticker.lower()}_{args.timeframe.strip().lower()}.csv"
    return args


def parse_timeframe(value: str) -> int:
    match = re.fullmatch(r"(\d+)([mhd])", value.strip().lower())
    if not match:
        raise argparse.ArgumentTypeError("timeframe must look like 5m, 2h, or 1d")
    amount = int(match.group(1))
    multiplier = {"m": 1, "h": 60, "d": 1440}[match.group(2)]
    return amount * multiplier


def parse_history(value: str) -> Decimal:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)y", value.strip().lower())
    years = Decimal(match[1]) if match else Decimal(0)
    if years <= 0:
        raise argparse.ArgumentTypeError("history must be a positive number of years, e.g. 1y or 1.5y")
    return years


def parse_start_date(value: str) -> date:
    try:
        start_date = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("start date must be a valid YYYY-MM-DD date") from exc
    if start_date.isoformat() != value:
        raise argparse.ArgumentTypeError("start date must use YYYY-MM-DD format")
    return start_date


def format_end_datetime(value: datetime) -> str:
    """Format a timezone-aware UTC datetime accepted by IBKR."""
    return value.astimezone(timezone.utc).strftime("%Y%m%d %H:%M:%S UTC")


def bar_timestamp(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def wait_for_pacing(request_times: deque[float]) -> None:
    """Respect IBKR's 60 historical requests per 10-minute pacing limit."""
    now = time.monotonic()
    while request_times and now - request_times[0] >= 600:
        request_times.popleft()
    if len(request_times) >= 60:
        time.sleep(max(0.0, 600 - (now - request_times[0]) + 0.05))
        request_times.popleft()


def fetch_bars(
    ib: IB,
    contract: Any,
    years: int | Decimal | None,
    timeframe_minutes: int,
    pause: float,
    what_to_show: str = "TRADES",
    use_rth: bool = True,
    *,
    start_date: date | None = None,
) -> list[Any]:
    bar_size = BAR_SIZE_BY_MINUTES[timeframe_minutes]
    chunk_days = CHUNK_DAYS_BY_MINUTES[timeframe_minutes]
    end = datetime.now(timezone.utc)
    end_day = end.date()
    lookback = timedelta(days=math.ceil(365 * years)) if years is not None else None
    if start_date is not None:
        start = datetime.combine(start_date, datetime.min.time(), timezone.utc)
        if lookback is not None and lookback <= end - start:
            end = start + lookback
            end_day = end.date() - timedelta(days=1)
    elif lookback is not None:
        start = end - lookback
    else:
        raise ValueError("A history lookback or start date is required.")
    request_times: deque[float] = deque()
    bars_by_timestamp: dict[str, Any] = {}

    while end > start:
        wait_for_pacing(request_times)
        request_end = end
        duration_days = min(chunk_days, max(1, (end - start).days + 1))
        print(f"Requesting {bar_size} bars ending {format_end_datetime(request_end)}...")
        bars = ib.reqHistoricalData(
            contract,
            endDateTime=format_end_datetime(request_end),
            durationStr=f"{duration_days} D",
            barSizeSetting=bar_size,
            whatToShow=what_to_show,
            useRTH=int(use_rth),
            formatDate=2,
            keepUpToDate=False,
            chartOptions=[],
        )
        request_times.append(time.monotonic())
        for bar in bars:
            bars_by_timestamp[bar_timestamp(bar.date)] = bar
        if bars:
            oldest = min(bar_timestamp(bar.date) for bar in bars)
            oldest_value = next(bar.date for bar in bars if bar_timestamp(bar.date) == oldest)
            if isinstance(oldest_value, datetime):
                candidate_end = oldest_value.astimezone(timezone.utc) - timedelta(seconds=1)
                # A defensive fallback prevents a faulty/mock response that
                # contains only bars newer than the requested end from causing
                # an endless loop.
                end = candidate_end if candidate_end < end else end - timedelta(days=duration_days)
            else:
                end -= timedelta(days=duration_days)
        else:
            end -= timedelta(days=duration_days)
        if pause:
            time.sleep(pause)

    # IBKR's duration is not always a calendar-day guarantee.  For daily bars,
    # a request such as ``365 D`` can return roughly 365 trading candles,
    # reaching well beyond one calendar year.  Trim the accumulated response
    # to the exact requested calendar window before writing the CSV.
    start_day = start.date()
    filtered = []
    for key in sorted(bars_by_timestamp):
        timestamp = key[:10]
        try:
            bar_day = datetime.strptime(timestamp, "%Y-%m-%d").date()
        except ValueError:
            continue
        if start_day <= bar_day <= end_day:
            filtered.append(bars_by_timestamp[key])
    return filtered


def write_csv(path: Path, bars: list[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume", "average", "bar_count"])
        for bar in bars:
            writer.writerow([
                bar_timestamp(bar.date),
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
                bar.average,
                bar.barCount,
            ])


def annualized_purchase_return(purchases: list[tuple[date, float]]) -> float | None:
    """Find the annual rate that compounds the dated purchases to their ending value."""
    last_day, last_close = purchases[-1]
    if purchases[0][0] == last_day:
        return None

    # The final unit is bought at its ending mark, so its cash flows cancel.
    earlier = purchases[:-1]
    if math.fsum(close for _, close in earlier) == len(earlier) * last_close:
        return 0.0
    target = math.log(last_close) + math.log(len(earlier))
    cash_flows = [((last_day - day).days / 365, math.log(close) - target) for day, close in earlier]

    def reaches_ending_value(log_rate: float) -> bool:
        growth = [log_weight + years * log_rate for years, log_weight in cash_flows]
        return max(growth) >= 0 or math.fsum(map(math.exp, growth)) >= 1

    lower, upper = -1.0, 1.0
    while reaches_ending_value(lower):
        lower *= 2
    while not reaches_ending_value(upper):
        upper *= 2
    for _ in range(64):
        mid = (lower + upper) / 2
        if reaches_ending_value(mid):
            upper = mid
        else:
            lower = mid
    log_rate = (lower + upper) / 2
    try:
        return math.expm1(log_rate)
    except OverflowError:
        return math.inf


def print_average_close(bars: list[Any], symbol: str, units: str) -> None:
    closes = [bar.close for bar in bars]
    if not closes or any(not math.isfinite(close) or close <= 0 for close in closes):
        raise SystemExit("IBKR did not return valid daily closes for the requested period.")
    purchases = [(date.fromisoformat(bar_timestamp(bar.date)[:10]), bar.close) for bar in bars]
    last_day, last_close = purchases[-1]
    pnl = math.fsum(last_close - close for close in closes)
    annualized = annualized_purchase_return(purchases)
    print(f"{symbol} average daily close: {fmean(closes):,.4f} {units} ({len(closes):,} bars)")
    print(f"Estimated total P&L at {last_day}: {pnl:+,.2f} {units} (one unit bought per close)")
    if annualized is None:
        annualized_text = "N/A (requires at least two closing dates)"
    elif math.isinf(annualized):
        annualized_text = "Outside numeric range"
    else:
        annualized_text = f"{annualized:+,.2%}"
    print(f"Annualized return (money-weighted): {annualized_text}")


def main() -> int:
    args = parse_args()
    contract_type = Index if args.security_type == "index" else Stock
    contract = contract_type(args.ticker, args.exchange, args.currency)
    ib = IB()
    print(f"Connecting to IBKR at {args.host}:{args.port} with client ID {args.client_id}...")
    client_id = connect_with_client_id_retry(ib, args.host, args.port, args.client_id, timeout=10)
    print(f"Connected to IBKR with client ID {client_id}.")
    ib.reqMarketDataType(args.market_data_type)
    try:
        qualified = ib.qualifyContracts(contract)
        if not qualified:
            raise SystemExit(f"IBKR could not resolve {args.ticker} as a {args.security_type} "
                             f"on {args.exchange} in {args.currency}. Check the ticker, contract type, exchange, and currency.")
        contract = qualified[0]
        bars = fetch_bars(
            ib,
            contract,
            args.years,
            args.timeframe_minutes,
            args.request_pause,
            what_to_show=args.what_to_show,
            use_rth=not args.include_extended_hours,
            start_date=args.start_date,
        )
        if args.average_close:
            units = "index points" if args.security_type == "index" else contract.currency
            print_average_close(bars, contract.symbol, units)
        else:
            write_csv(args.output, bars)
            print(f"Wrote {len(bars):,} candles to {args.output}")
    finally:
        ib.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
