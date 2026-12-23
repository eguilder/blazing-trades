#!/usr/bin/env python3
"""Read-only IBKR portfolio review using the Pine-based CSP wheel rules."""

from __future__ import annotations

import argparse
import math
import os
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from csp_wheel_backtest import (
    SHARES_PER_CONTRACT, Bar, Portfolio, Put, describe_event, load_rules, review_day, target_d1, volatility_series,
)
from ibkr_connection import connect_with_client_id_retry, preferred_client_id
from ibkr_historical import IB, Stock, fetch_bars


def portfolio_state(positions, account: str, symbol: str, currency: str) -> Portfolio:
    state = Portfolio()
    for row in positions:
        contract = row.contract
        if row.account != account or contract.symbol.upper() != symbol or contract.currency != currency:
            continue
        quantity = row.position
        if contract.secType == "STK" and quantity:
            if quantity < 0 or quantity % SHARES_PER_CONTRACT:
                raise ValueError(f"{symbol} shares must be held in long {SHARES_PER_CONTRACT}-share lots for this model.")
            if not math.isfinite(row.avgCost) or row.avgCost <= 0:
                raise ValueError(f"IBKR did not provide a usable average share cost for {symbol}.")
            state.assigned_lots += int(quantity) // SHARES_PER_CONTRACT
            state.assigned_cost += quantity * row.avgCost
        elif contract.secType == "OPT" and contract.right == "P" and quantity < 0:
            if quantity % 1 or float(contract.multiplier or 0) != SHARES_PER_CONTRACT:
                raise ValueError(f"{symbol} short puts must be standard whole contracts with a 100-share multiplier.")
            expiry = datetime.strptime(contract.lastTradeDateOrContractMonth[:8], "%Y%m%d").date()
            state.puts.append(Put(-int(quantity), contract.strike, expiry))
    state.puts.sort(key=lambda put: (put.expiry, put.strike))
    return state


def completed_bars(broker_bars, now: datetime) -> list[Bar]:
    eastern = now.astimezone(ZoneInfo("America/New_York"))
    daily = {}
    for broker_bar in broker_bars:
        day = date.fromisoformat(str(broker_bar.date)[:10])
        if day > eastern.date() or (day == eastern.date() and eastern.time() < time(16)):
            continue
        if math.isfinite(broker_bar.close) and broker_bar.close > 0:
            daily[day] = Bar(day, broker_bar.close)
    return [daily[day] for day in sorted(daily)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker", help="US-listed stock or ETF ticker, e.g. AGQ")
    parser.add_argument("--ruleset", type=Path, help="CSP wheel ruleset JSON (default: data/csp_wheel_rules.json)")
    parser.add_argument("--account", help="IBKR account to inspect (required if multiple accounts are connected)")
    parser.add_argument("--last-entry", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="Last new put sale date for checking entry spacing")
    parser.add_argument("--host", default=os.getenv("IB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("IB_PORT", "7496")))
    parser.add_argument("--client-id", type=int, default=preferred_client_id("IB_CSP_WHEEL_CLIENT_ID"))
    parser.add_argument("--exchange", default=os.getenv("IB_STOCK_EXCHANGE", "SMART"))
    parser.add_argument("--currency", default=os.getenv("IB_STOCK_CURRENCY", "USD"))
    parser.add_argument("--market-data-type", type=int, choices=(1, 2, 3, 4), default=3)
    args = parser.parse_args()
    try:
        rules = load_rules(args.ruleset)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    symbol = args.ticker.upper()
    currency = args.currency.upper()
    ib = IB()
    try:
        client_id = connect_with_client_id_retry(ib, args.host, args.port, args.client_id, timeout=10, readonly=True)
        print(f"Connected to IBKR with client ID {client_id}.")
        accounts = ib.managedAccounts()
        account = args.account or (accounts[0] if len(accounts) == 1 else None)
        if account not in accounts:
            raise ValueError("Select a connected IBKR account with --account.")
        state = portfolio_state(ib.positions(), account, symbol, currency)
        entry_history_known = args.last_entry is not None or not (state.puts or state.assigned_lots)

        stock = Stock(symbol, args.exchange, currency)
        if not ib.qualifyContracts(stock):
            raise ValueError(f"IBKR could not qualify {symbol} on {args.exchange} in {currency}.")
        ib.reqMarketDataType(args.market_data_type)
        bars_needed = max(rules.rv_days + rules.regime_days + 2, rules.entry_spacing + 2)
        history_years = max(1, math.ceil(bars_needed / 220))
        broker_bars = fetch_bars(ib, stock, history_years, 1440, 0.25)
        now = datetime.now(ZoneInfo("America/New_York"))
        bars = completed_bars(broker_bars, now)
        if not bars or (vol := volatility_series(bars, rules)[-1]) is None:
            raise ValueError(f"IBKR returned too few completed daily bars for the volatility model ({len(bars)} available).")
        if args.last_entry is not None:
            if args.last_entry > now.date():
                raise ValueError("--last-entry cannot be in the future.")
            bars_since_entry = sum(bar.day > args.last_entry for bar in bars)
            state.last_entry = len(bars) - 1 - bars_since_entry

        bar = bars[-1]
        print(f"{symbol} | {bar.day} close {bar.close:,.2f} {currency}")
        print(f"Realized volatility {vol.realized:.2%} | Entry threshold {vol.threshold:.2%} | Modeled IV {vol.iv:.2%}")
        print(f"Short puts {state.open_contracts} | Shares counted as assigned {state.assigned_lots * SHARES_PER_CONTRACT}")
        print(f"Cash committed {state.committed:,.2f} {currency}")
        review = review_day(state, bar, len(bars) - 1, vol, rules, target_d1(rules.target_delta),
                            entry_history_known=entry_history_known)
        for put, delta, reason in review.held:
            print(f"HOLD {put.quantity} x {put.expiry} {put.strike:g} P | Modeled absolute delta {delta:.3f} | {reason}")
        for event in review.events:
            print(describe_event(event))
        print(f"New entry | {review.entry_status}")
    except (ConnectionError, OSError, ValueError) as exc:
        parser.error(str(exc))
    finally:
        ib.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
