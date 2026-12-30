#!/usr/bin/env python3
"""Stateless, read-only IBKR spot-check for short strangles.

The script reads option positions from the connected IBKR account, requests
model Greeks for the current short legs and nearby chain contracts, and prints
one of HOLD, REPOSITION, ROLL, HEDGE, or TEMPORARY_CLOSE_REVIEW.  It never submits
orders and writes no files.

Delayed or delayed-frozen market data can be selected, so the report can also
be run outside regular market hours.  IBKR must still be connected and able to
return contract definitions/model data for the account's instruments.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import math
import os
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable

asyncio.set_event_loop(asyncio.new_event_loop())

from ib_insync import IB, Option, Stock  # noqa: E402
from ibkr_connection import connect_with_client_id_retry, preferred_client_id
import short_strangle_rules as shared_rules
from short_strangle_rules import (
    configure_ruleset,
    classify_position,
    is_monthly_expiry,
)


DEFAULT_HOST = os.getenv("IB_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.getenv("IB_PORT", "7496"))
DEFAULT_CLIENT_ID = preferred_client_id("IB_STRANGLE_CLIENT_ID")
DEFAULT_EXCHANGE = os.getenv("IB_OPTION_EXCHANGE", "SMART")
DEFAULT_STOCK_EXCHANGE = os.getenv("IB_STOCK_EXCHANGE", "SMART")
DEFAULT_CURRENCY = os.getenv("IB_OPTION_CURRENCY", "USD")
# Delayed-frozen (4) is the useful outside-hours mode.  IBKR can return the
# last available quote/model values after the regular session has closed.
DEFAULT_MARKET_DATA_TYPE = int(os.getenv("IB_MARKET_DATA_TYPE", "4"))
DEFAULT_WAIT = float(os.getenv("IB_STRANGLE_WAIT", "8"))
CHAIN_QUOTE_BATCH_SIZE = 40
RULE_CONSTANT_NAMES = (
    "ALERT_DELTA", "CLOSE_REVIEW_DELTA", "ENTRY_DELTA", "HEDGE_MAX_CALL_DELTA",
    "LOW_DELTA_REPLACE_BELOW", "LOW_DELTA_TRIGGER",
    "LONG_REPOSITION_MIN_DTE", "REPLACEMENT_DELTA", "EARLY_REPOSITION_MAX_DTE",
    "EARLY_REPOSITION_MIN_DTE", "HEDGE_MIN_UNTESTED_DELTA",
    "HEDGE_MAX_UNTESTED_DELTA", "ROLL_DTE", "THREAT_DELTA", "VOL_SPIKE_RATIO",
    "SINGLE_LEG_KEEP_DELTA_MIN", "LOW_DELTA_REPLACEMENT_TARGET",
)


def activate_ruleset(path: Path) -> dict:
    selected = configure_ruleset(path)
    for name in RULE_CONSTANT_NAMES:
        globals()[name] = getattr(shared_rules, name)
    return selected


@dataclass
class Leg:
    contract: object
    quantity: float
    delta: float | None = None
    theta: float | None = None
    implied_volatility: float | None = None
    underlying_price: float | None = None
    premium: float | None = None
    mid_price: float | None = None
    gamma: float | None = None
    vega: float | None = None

    @property
    def symbol(self) -> str:
        return str(getattr(self.contract, "symbol", "")).upper()

    @property
    def right(self) -> str:
        return str(getattr(self.contract, "right", "")).upper()

    @property
    def strike(self) -> float:
        return float(getattr(self.contract, "strike", 0.0))

    @property
    def expiry(self) -> str:
        return normalize_expiry(getattr(self.contract, "lastTradeDateOrContractMonth", ""))

    @property
    def dte(self) -> int:
        expiry = parse_expiry(self.expiry)
        return max(0, (expiry - date.today()).days)


@dataclass
class ChainQuote:
    contract: object
    delta: float | None
    theta: float | None
    implied_volatility: float | None
    mid_price: float | None = None
    quote_price: float | None = None
    delta_estimated: bool = False
    bid: float | None = None
    ask: float | None = None
    computation: object | None = None

    @property
    def abs_delta(self) -> float | None:
        return abs(self.delta) if self.delta is not None else None


def valid_number(value: object) -> bool:
    try:
        return value is not None and math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def signed_short_delta(leg: Leg, option_delta: float | None = None) -> float | None:
    """Convert a model option delta to the short position's signed delta."""
    delta = leg.delta if option_delta is None else option_delta
    if delta is None:
        return None
    return float(delta) * (-1 if leg.quantity < 0 else 1)


def combo_greek(legs, field, replacements=None, changed_rights=(), *, wings=()):
    """Signed per-share total for all option quantities, retaining longs on adjustments."""
    changed = set(changed_rights)
    total = 0.0
    for right, leg in legs.items():
        source = (replacements or {}).get(right) if right in changed else leg
        value = getattr(source, field, None)
        if not valid_number(value):
            return None
        total += float(value) * leg.quantity
    for wing in wings:
        value = getattr(wing, field)
        if not valid_number(value):
            return None
        total += float(value) * wing.quantity
    return total


def combo_position_delta(legs, replacements=None, changed_rights=(), *, wings=()):
    return combo_greek(legs, "delta", replacements, changed_rights, wings=wings)


def account_liquidity_in_currency(ib, account, currency):
    """Return account excess liquidity in the combo's quote currency."""
    if not account or not currency:
        return None
    try:
        balances = {
            row.currency: float(row.value)
            for row in ib.accountSummary(account)
            if row.account == account and row.tag == "ExcessLiquidity"
            and valid_number(row.value) and abs(float(row.value)) < 1e100
        }
        if currency in balances:
            return balances[currency]
        if len(balances) != 1:
            return None
        source, amount = next(iter(balances.items()))
        rates = {
            row.currency: float(row.value)
            for row in ib.accountValues(account)
            if row.account == account and row.tag == "ExchangeRate"
            and valid_number(row.value) and float(row.value) > 0
        }
        rates["BASE"] = 1.0
        if source in rates and currency in rates:
            return amount * rates[source] / rates[currency]
    except Exception:
        return None
    return None


def call_wings(call, wings):
    return [leg for leg in wings if leg.right == "C" and leg.quantity > 0
            and leg.symbol == call.symbol and leg.expiry == call.expiry and leg.strike > call.strike]


def call_spread_greeks(call, wings):
    """Signed position Greeks. A missing quote only affects its own Greek."""
    longs = call_wings(call, wings)
    if not longs:
        return None
    result = {}
    for field in ("delta", "theta", "gamma", "vega"):
        total = combo_greek({"C": call}, field, wings=longs)
        result[field] = round(total, 12) if total is not None else None
    return result


def format_call_spread(spread):
    return "Net call: " + ", ".join(
        f"{field} {value:+.4f}" if value is not None else f"{field} n/a"
        for field, value in spread.items()
    )


def set_gamma_vega(leg, greeks):
    for field in ("gamma", "vega"):
        value = getattr(greeks, field, None)
        setattr(leg, field, float(value) if valid_number(value) and 0 <= float(value) < 1e100 else None)


def rule_delta(leg, wings):
    if leg.right == "C":
        spread = call_spread_greeks(leg, wings)
        if spread is not None:
            return spread["delta"]
    return signed_short_delta(leg)


def replacement_target(leg, wings, default):
    delta = rule_delta(leg, wings)
    if delta is not None and abs(delta) < SINGLE_LEG_KEEP_DELTA_MIN:
        return LOW_DELTA_REPLACEMENT_TARGET
    return default


def stock_hedge_for_adjustment(legs, replacements, spot, historical_vol, args, excess_liquidity, *, wings=()):
    """Size a long stock hedge from the complete combo after pricing the adjustment."""
    if (
        not valid_number(spot) or spot <= shared_rules.HEDGE_MIN_SPOT
        or not valid_number(excess_liquidity) or excess_liquidity < 0
        or not replacements
    ):
        return None
    put, call = legs["P"], legs["C"]
    net_call = rule_delta(call, wings)
    if (
        not valid_number(net_call) or not valid_number(put.delta)
        or not shared_rules.ALERT_DELTA < abs(net_call) <= args.hedge_max_call_delta
        or not shared_rules.HEDGE_MIN_UNTESTED_DELTA <= abs(put.delta) <= shared_rules.HEDGE_MAX_UNTESTED_DELTA
        or is_volatility_spike(legs.values(), historical_vol, args.vol_spike_ratio)
    ):
        return None

    spreads = []
    for right, quote in replacements.items():
        original = legs[right]
        if (
            quote is None or not valid_number(quote.bid) or not valid_number(quote.ask)
            or not 0 <= quote.bid <= quote.ask or quote.ask == 0
            or (quote.contract.strike == original.strike
                and normalize_expiry(quote.contract.lastTradeDateOrContractMonth) == normalize_expiry(original.expiry))
        ):
            return None
        spreads.append((quote.ask - quote.bid) / ((quote.bid + quote.ask) / 2))
    widest_spread = max(spreads)
    if widest_spread < 0.25 and not math.isclose(widest_spread, 0.25, rel_tol=1e-12):
        return None

    share_delta = buyback_value = 0.0
    for leg in (*legs.values(), *wings):
        multiplier = getattr(leg.contract, "multiplier", None)
        if (
            not valid_number(leg.delta) or abs(leg.delta) > 1 or not valid_number(leg.quantity)
            or not valid_number(leg.mid_price) or leg.mid_price < 0
            or not valid_number(multiplier) or float(multiplier) <= 0
        ):
            return None
        share_delta += leg.delta * leg.quantity * float(multiplier)
        buyback_value -= leg.mid_price * leg.quantity * float(multiplier)
    shares = math.floor(-share_delta)
    risk_floor = 0.10 * excess_liquidity
    matched_contracts = min(abs(put.quantity), abs(call.quantity))
    neutral_shares = 0.10 * matched_contracts * float(call.contract.multiplier)
    if (
        shares < 1 or -share_delta <= neutral_shares or math.isclose(-share_delta, neutral_shares, rel_tol=1e-12)
        or buyback_value <= risk_floor or math.isclose(buyback_value, risk_floor, rel_tol=1e-12)
    ):
        return None
    return shares, [
        f"widest proposed opening spread is {widest_spread:.1%} of its midpoint (at least 25%)",
        f"combo buyback value at mids ({buyback_value:,.2f}) exceeds 10% of excess liquidity ({excess_liquidity:,.2f})",
        f"buy {shares} shares to move net combo delta from {share_delta:+.2f} to {share_delta + shares:+.2f} share equivalents",
    ]


def normalize_expiry(value: object) -> str:
    text = str(value or "").replace("-", "")
    return text[:8]


def parse_expiry(value: str) -> date:
    return datetime.strptime(normalize_expiry(value), "%Y%m%d").date()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only IBKR short-strangle spot-check for portfolio option positions."
    )
    parser.add_argument("--ruleset", type=Path, required=True,
                        help="Path to the ruleset JSON to use (required)")
    parser.add_argument("--symbol", "--ticker", help="Only inspect this underlying; default is all portfolio underlyings")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--client-id", type=int, default=DEFAULT_CLIENT_ID)
    parser.add_argument("--exchange", default=DEFAULT_EXCHANGE, help="Option exchange fallback")
    parser.add_argument("--stock-exchange", default=DEFAULT_STOCK_EXCHANGE)
    parser.add_argument("--currency", default=DEFAULT_CURRENCY)
    parser.add_argument("--market-data-type", type=int, choices=(1, 2, 3, 4), default=DEFAULT_MARKET_DATA_TYPE,
                        help="1 live, 2 frozen, 3 delayed, 4 delayed-frozen (default: %(default)s)")
    parser.add_argument("--wait", type=float, default=DEFAULT_WAIT, help="Seconds to wait for each model quote")
    parser.add_argument("--target-delta", type=float)
    parser.add_argument("--threat-delta", type=float)
    parser.add_argument("--close-delta", type=float)
    parser.add_argument("--vol-spike-ratio", type=float,
                        help="IV/HV ratio treated as a volatility spike")
    parser.add_argument("--hedge-max-call-delta", type=float,
                        help="Upper call delta for the HEDGE alternative")
    parser.add_argument("--risk-free-rate", type=float, default=0.05,
                        help="Annualized rate used only for the outside-hours fallback model")
    args = parser.parse_args()
    try:
        args.ruleset = args.ruleset.expanduser().resolve()
        parameters = activate_ruleset(args.ruleset)["parameters"]
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"could not load ruleset {args.ruleset}: {exc}")
    for destination, env_var, parameter in (
        ("target_delta", "IB_STRANGLE_TARGET_DELTA", "replacement_delta"),
        ("threat_delta", "IB_STRANGLE_THREAT_DELTA", "threat_delta"),
        ("close_delta", "IB_STRANGLE_CLOSE_DELTA", "close_review_delta"),
        ("vol_spike_ratio", "IB_STRANGLE_VOL_RATIO", "vol_spike_ratio"),
        ("hedge_max_call_delta", "IB_STRANGLE_HEDGE_MAX_CALL_DELTA", "hedge_max_call_delta"),
    ):
        if getattr(args, destination) is None:
            value = os.environ.get(env_var, parameters[parameter])
            try:
                setattr(args, destination, float(value))
            except ValueError:
                parser.error(f"{env_var} must be a number")
    return args


def connect(args: argparse.Namespace) -> IB:
    ib = IB()
    client_id = connect_with_client_id_retry(ib, args.host, args.port, args.client_id, timeout=8)
    print(f"Connected to IBKR with client ID {client_id}.")
    ib.reqMarketDataType(args.market_data_type)
    return ib


def fetch_option_positions(
    ib: IB, symbol: str | None = None, positions: Iterable[object] | None = None,
) -> list[object]:
    wanted = symbol.upper() if symbol else None
    return [
        position for position in (positions if positions is not None else ib.positions())
        if getattr(position.contract, "secType", "").upper() == "OPT"
        and float(position.position) != 0
        and (wanted is None or position.contract.symbol.upper() == wanted)
    ]


def fetch_stock_positions(positions: Iterable[object], symbol: str) -> list[object]:
    """Return all open stock positions for an option underlying."""
    wanted = symbol.upper()
    return [
        position for position in positions
        if getattr(position.contract, "secType", "").upper() == "STK"
        and float(position.position) != 0
        and str(getattr(position.contract, "symbol", "")).upper() == wanted
    ]


def market_contract(contract: object, exchange: str) -> object:
    result = copy.copy(contract)
    if not getattr(result, "exchange", ""):
        result.exchange = exchange
    return result


def ticker_values(ticker: object) -> Iterable[object]:
    for name in ("marketPrice", "last", "markPrice", "close", "bid", "ask",
                 "delayedLast", "delayedClose", "delayedBid", "delayedAsk"):
        value = getattr(ticker, name, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                value = None
        yield value


def underlying_price_candidates(ticker: object) -> Iterable[object]:
    """Prefer current/mark prices; leave the prior close as a last resort."""
    for name in ("markPrice", "last", "delayedLast", "bid", "ask", "delayedBid", "delayedAsk", "close", "delayedClose"):
        value = getattr(ticker, name, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                value = None
        yield value


def available_greeks(ticker: object) -> object | None:
    """Return the best Greeks snapshot available from live or frozen ticks."""
    for name in ("modelGreeks", "lastGreeks", "bidGreeks", "askGreeks"):
        greeks = getattr(ticker, name, None)
        if greeks is not None and valid_number(getattr(greeks, "delta", None)) and abs(float(greeks.delta)) <= 1:
            return greeks
    return None


def estimated_delta(contract: object, spot: float | None, volatility: float | None,
                    risk_free_rate: float) -> float | None:
    """Estimate delta from IBKR spot/HV when no option Greeks tick is returned."""
    if not (valid_number(spot) and float(spot) > 0 and valid_number(volatility) and float(volatility) > 0):
        return None
    try:
        expiry = parse_expiry(getattr(contract, "lastTradeDateOrContractMonth", ""))
        years = max((expiry - date.today()).days, 1) / 365.0
        strike = float(contract.strike)
        vol = float(volatility)
        d1 = (
            math.log(float(spot) / strike)
            + (risk_free_rate + 0.5 * vol * vol) * years
        ) / (vol * math.sqrt(years))
        normal_cdf = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
        return normal_cdf if str(contract.right).upper() == "C" else normal_cdf - 1.0
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        return None


def estimated_theta(contract: object, spot: float | None, volatility: float | None,
                    risk_free_rate: float) -> float | None:
    """Estimate option theta per share per day from IBKR spot/HV."""
    if not (valid_number(spot) and float(spot) > 0 and valid_number(volatility) and float(volatility) > 0):
        return None
    try:
        expiry = parse_expiry(getattr(contract, "lastTradeDateOrContractMonth", ""))
        years = max((expiry - date.today()).days, 1) / 365.0
        strike = float(contract.strike)
        vol = float(volatility)
        sqrt_years = math.sqrt(years)
        d1 = (
            math.log(float(spot) / strike)
            + (risk_free_rate + 0.5 * vol * vol) * years
        ) / (vol * sqrt_years)
        d2 = d1 - vol * sqrt_years
        normal_pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
        normal_cdf_d2 = 0.5 * (1.0 + math.erf(d2 / math.sqrt(2.0)))
        discount = math.exp(-risk_free_rate * years)
        common = -(float(spot) * normal_pdf * vol) / (2.0 * sqrt_years)
        if str(contract.right).upper() == "C":
            annual_theta = common - risk_free_rate * strike * discount * normal_cdf_d2
        else:
            annual_theta = common + risk_free_rate * strike * discount * (1.0 - normal_cdf_d2)
        return annual_theta / 365.0
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        return None
def bid_ask_prices(ticker: object) -> tuple[float | None, float | None]:
    bid = getattr(ticker, "bid", None)
    ask = getattr(ticker, "ask", None)
    if valid_number(bid) and valid_number(ask) and float(bid) >= 0 and float(ask) >= float(bid):
        return float(bid), float(ask)
    return None, None


def bid_ask_mid(ticker: object) -> float | None:
    bid, ask = bid_ask_prices(ticker)
    return (bid + ask) / 2.0 if bid is not None and ask is not None else None


def implied_move_limits(spot: float | None, put_price: float | None,
                        call_price: float | None) -> tuple[float, float] | None:
    if spot is None or put_price is None or call_price is None:
        return None
    width = put_price + call_price
    return spot - width, spot + width


def request_model(ib: IB, contract: object, wait: float, exchange: str) -> tuple[object | None, float | None, float | None]:
    requested = market_contract(contract, exchange)
    # Explicitly ask for option quote/IV ticks.  This is important for
    # delayed-frozen data: Mosaic may display a model value while an API
    # request with an empty generic-tick list returns no modelGreeks object.
    try:
        qualified = ib.qualifyContracts(requested)
        requested = qualified[0] if qualified else requested
    except Exception:
        # A position contract can already be fully qualified.  Keep using it
        # if contract qualification is temporarily unavailable.
        pass
    ticker = ib.reqMktData(requested, "100,101,104,106", False, False)
    try:
        elapsed = 0.0
        while elapsed < wait:
            greeks = available_greeks(ticker)
            if greeks is not None:
                return greeks, next((float(v) for v in ticker_values(ticker) if valid_number(v) and float(v) >= 0), None), bid_ask_mid(ticker)
            ib.sleep(0.25)
            elapsed += 0.25
        return available_greeks(ticker), next((float(v) for v in ticker_values(ticker) if valid_number(v) and float(v) >= 0), None), bid_ask_mid(ticker)
    finally:
        ib.cancelMktData(requested)


def request_underlying(ib: IB, symbol: str, args: argparse.Namespace) -> tuple[float | None, float | None]:
    stock = Stock(symbol, args.stock_exchange, args.currency)
    qualified = ib.qualifyContracts(stock)
    requested = qualified[0] if qualified else stock
    ticker = ib.reqMktData(requested, "104,106,221,233", False, False)
    try:
        elapsed = 0.0
        while elapsed < args.wait:
            candidates = list(underlying_price_candidates(ticker))
            # Do not treat the prior close as the current spot while IBKR is
            # still delivering mark/last data.  This matters outside hours,
            # when close can be materially stale while markPrice is current.
            spot = next((float(v) for v in candidates[:7] if valid_number(v) and float(v) > 0), None)
            historical_vol = getattr(ticker, "histVolatility", None)
            if spot is not None:
                return spot, float(historical_vol) if valid_number(historical_vol) else None
            ib.sleep(0.25)
            elapsed += 0.25
        candidates = list(underlying_price_candidates(ticker))
        spot = next((float(v) for v in candidates[:7] if valid_number(v) and float(v) > 0), None)
        if spot is None:
            spot = next((float(v) for v in candidates[7:] if valid_number(v) and float(v) > 0), None)
        historical_vol = getattr(ticker, "histVolatility", None)
        return spot, float(historical_vol) if valid_number(historical_vol) else None
    finally:
        ib.cancelMktData(requested)


def actual_contracts(ib: IB, symbol: str, expiry: str, exchange: str, currency: str) -> list[object]:
    if not is_monthly_expiry(expiry):
        return []
    template = Option(symbol, expiry, 0, "", exchange, currency=currency)
    details = ib.reqContractDetails(template)
    unique = {detail.contract.conId: detail.contract for detail in details if getattr(detail.contract, "conId", 0)}
    return list(unique.values())


def chain_quotes(ib: IB, contracts: list[object], wait: float, exchange: str,
                 spot: float | None, historical_vol: float | None,
                 risk_free_rate: float) -> list[ChainQuote]:
    """Quote every listed strike in bounded batches."""
    quotes = []
    for start in range(0, len(contracts), CHAIN_QUOTE_BATCH_SIZE):
        batch = contracts[start:start + CHAIN_QUOTE_BATCH_SIZE]
        quotes.extend(quote_chain_batch(ib, batch, wait, exchange, spot, historical_vol, risk_free_rate))
    return quotes


def quote_chain_batch(ib: IB, contracts: list[object], wait: float, exchange: str,
                      spot: float | None, historical_vol: float | None,
                      risk_free_rate: float) -> list[ChainQuote]:
    subscriptions = []
    try:
        for contract in contracts:
            market = market_contract(contract, exchange)
            # Contract details already identify the listed option by conId.
            subscriptions.append((market, ib.reqMktData(market, "100,101,104,106", False, False)))
        elapsed = 0.0
        while elapsed < wait and not all(available_greeks(ticker) is not None for _, ticker in subscriptions):
            ib.sleep(0.25)
            elapsed += 0.25
        quotes = []
        for contract, ticker in subscriptions:
            greeks = available_greeks(ticker)
            delta = float(greeks.delta) if greeks is not None and valid_number(greeks.delta) else estimated_delta(
                contract, spot, historical_vol, risk_free_rate
            )
            implied_volatility = (
                float(greeks.impliedVolatility)
                if greeks is not None and valid_number(getattr(greeks, "impliedVolatility", None))
                else historical_vol
            )
            bid, ask = bid_ask_prices(ticker)
            quotes.append(ChainQuote(
                contract=contract,
                delta=delta,
                theta=float(greeks.theta) if greeks is not None and valid_number(getattr(greeks, "theta", None)) else estimated_theta(
                    contract, spot, historical_vol, risk_free_rate
                ),
                implied_volatility=implied_volatility,
                mid_price=bid_ask_mid(ticker),
                quote_price=next((float(v) for v in ticker_values(ticker) if valid_number(v) and float(v) >= 0), None),
                delta_estimated=greeks is None and delta is not None,
                bid=bid,
                ask=ask,
                computation=greeks,
            ))
        return quotes
    finally:
        for contract, _ in subscriptions:
            ib.cancelMktData(contract)


def replacement_abs_delta(quote, leg=None, wings=()):
    if not wings or leg is None or leg.right != "C":
        return quote.abs_delta
    candidate = Leg(quote.contract, leg.quantity, delta=quote.delta)
    # Retain the long wing when moving the short strike within the vertical.
    if candidate.expiry == leg.expiry:
        longs = call_wings(leg, wings)
        if longs and (candidate.strike == leg.strike or any(candidate.strike >= w.strike for w in longs)):
            return None
    delta = rule_delta(candidate, wings)
    return abs(delta) if delta is not None else None


def nearest_delta(quotes: Iterable[ChainQuote], right: str, target: float, *, leg=None, wings=()) -> ChainQuote | None:
    acceptable = []
    for quote in quotes:
        if getattr(quote.contract, "right", "").upper() != right:
            continue
        delta = replacement_abs_delta(quote, leg, wings)
        if delta is not None and delta <= target + 1e-9:
            acceptable.append((delta, quote))
    if not acceptable:
        return None
    return max(acceptable, key=lambda item: (item[0], -float(item[1].contract.strike)))[1]


def option_pairs(options, leg_type=Leg):
    """Pair shorts by expiry first, retaining distinct pairs with the same expiry."""
    legs = [leg_type(position.contract, float(position.position)) for position in options]
    puts = sorted((leg for leg in legs if leg.right == "P"), key=lambda leg: leg.expiry)
    calls = sorted((leg for leg in legs if leg.right == "C"), key=lambda leg: leg.expiry)
    unmatched_puts = []
    for put in puts:
        call = next((leg for leg in calls if leg.expiry == put.expiry), None)
        if call is None:
            unmatched_puts.append(put)
        else:
            calls.remove(call)
            yield put.symbol, put.expiry, {"P": put, "C": call}
    for put in unmatched_puts:
        if not calls:
            break
        expiry = parse_expiry(put.expiry)
        call = min(calls, key=lambda leg: abs((parse_expiry(leg.expiry) - expiry).days))
        calls.remove(call)
        yield put.symbol, f"P {put.expiry} / C {call.expiry}", {"P": put, "C": call}


def match_wings(pairs, long_options, leg_type=Leg):
    """Allocate longs once within one account, symbol, currency, trading class and multiplier."""
    longs = [leg_type(position.contract, float(position.position)) for position in long_options]
    remaining = [leg.quantity for leg in longs]
    needed = {(index, right): abs(leg.quantity)
              for index, (_, _, legs) in enumerate(pairs) for right, leg in legs.items()}
    candidates = []
    for index, (_, _, legs) in enumerate(pairs):
        for wing_index, wing in enumerate(longs):
            short = legs.get(wing.right)
            if short is None or wing.expiry != short.expiry:
                continue
            distance = (wing.strike - short.strike) * (1 if short.right == "C" else -1)
            if distance > 0:
                candidates.append((distance, index, wing_index))
    wings = defaultdict(list)
    for _, index, wing_index in sorted(candidates):
        wing = longs[wing_index]
        key = (index, wing.right)
        quantity = min(needed[key], remaining[wing_index])
        if quantity > 0:
            wings[index].append(leg_type(wing.contract, quantity))
            needed[key] -= quantity
            remaining[wing_index] -= quantity
    # Include extra contracts and other expiries in exposure even when they
    # do not form a one-for-one vertical with a short.
    for wing, quantity in zip(longs, remaining):
        if quantity <= 0 or not pairs or wing.right not in ("P", "C"):
            continue
        def proximity(index):
            short = pairs[index][2][wing.right]
            return (abs(parse_expiry(short.expiry) - parse_expiry(wing.expiry)), abs(short.strike - wing.strike))

        index = min(range(len(pairs)), key=proximity)
        allocated = next((leg for leg in wings[index] if leg.contract is wing.contract), None)
        if allocated is None:
            wings[index].append(leg_type(wing.contract, quantity))
        else:
            allocated.quantity += quantity
    return wings


def combination_name(legs, wings):
    if not wings:
        return "Short strangle"
    put, call = legs["P"], legs["C"]
    if (put.expiry == call.expiry and put.strike < call.strike and put.quantity == call.quantity
            and all(wing.expiry == put.expiry and wing.quantity == -put.quantity and
                    (wing.strike > call.strike if wing.right == "C" else wing.strike < put.strike)
                    for wing in wings)):
        rights = sorted(wing.right for wing in wings)
        if rights == ["C"]:
            return "Jade lizard"
        if rights == ["C", "P"]:
            return "Iron condor"
    return "Short strangle with additional longs"


def group_legs(positions: Iterable[object]) -> dict[tuple[str, str], dict[str, Leg]]:
    # Preserve the original short-only mapping for callers that use expiry keys.
    by_symbol = defaultdict(list)
    for position in positions:
        if position.position < 0 and position.contract.right.upper() in ("P", "C"):
            by_symbol[position.contract.symbol.upper()].append(position)
    groups = {}
    for symbol, shorts in by_symbol.items():
        paired = set()
        for _, label, legs in option_pairs(shorts):
            groups[(symbol, label)] = legs
            paired.update(id(leg.contract) for leg in legs.values())
        for position in shorts:
            if id(position.contract) not in paired:
                leg = Leg(position.contract, float(position.position))
                groups[(symbol, leg.expiry)] = {leg.right: leg}
    return groups


def is_strike_breach(leg: Leg, spot: float | None) -> bool:
    return spot is not None and ((leg.right == "P" and spot <= leg.strike) or (leg.right == "C" and spot >= leg.strike))


def is_volatility_spike(legs: Iterable[Leg], historical_vol: float | None, ratio: float) -> bool:
    if historical_vol is None or historical_vol <= 0:
        return False
    return any(leg.implied_volatility is not None and leg.implied_volatility >= historical_vol * ratio for leg in legs)


def decision(legs: dict[str, Leg], spot: float | None, historical_vol: float | None,
             vol_ratio: float, threat_delta: float, close_delta: float, *, wings=()):
    put = legs.get("P")
    call = legs.get("C")
    spread = call_spread_greeks(call, wings) if call else None
    if spread and spread["delta"] is None:
        return shared_rules.RuleDecision("HOLD", ("Call spread delta unavailable for this review.",))
    result = classify_position(
        dte=min(leg.dte for leg in legs.values()),
        put_delta=put.delta if put else None,
        call_delta=spread["delta"] if spread else (call.delta if call else None),
        spot=spot,
        put_strike=put.strike if put else None,
        call_strike=call.strike if call else None,
        put_iv=put.implied_volatility if put else None,
        call_iv=call.implied_volatility if call else None,
        historical_vol=historical_vol,
        threat_delta=threat_delta,
        close_review_delta=close_delta,
        vol_spike_ratio=vol_ratio,
        explain_hold=True,
    )
    if spread:
        limit = shared_rules.ALERT_DELTA
        net_call = spread["delta"]
        call_alert = abs(net_call) >= limit
        status = "reached" if call_alert else "is below"
        detail = f"Net call Δ {net_call:+.3f} {status} the {limit:.3f} absolute delta alert."
        if result.action == "HOLD" and put and valid_number(put.delta):
            put_alert = abs(put.delta) >= limit
            put_status = "reached" if put_alert else "is below"
            reason = f"Put |Δ| {abs(put.delta):.3f} {put_status} its {limit:.3f} alert."
            if result.hold_alert:
                reason += f" No adjustment rule was met at {min(put.dte, call.dte)} DTE."
            return replace(result, reasons=(reason, detail),
                           reason_alerts=((reason, put_alert), (detail, call_alert)))
        return replace(result, reasons=(*result.reasons, detail), reason_alerts=((detail, call_alert),))
    return result


def print_rules(args: argparse.Namespace) -> None:
    risk_delta = shared_rules.PARAMETERS.get("risk_reposition_delta")
    risk_roll_delta = shared_rules.PARAMETERS.get("risk_roll_delta")
    print_block("RULES", [
        "Short-strangle spot check: read-only portfolio and option-chain review",
        f"Ruleset: {args.ruleset}",
        f"Call spreads: net higher-strike long calls at the same expiry, alert at |delta| >= {ALERT_DELTA:.3f}",
        "Expiration selection: standard monthly expirations only; weekly and daily contracts are excluded from suggestions",
        "Existing nonmonthly option legs: roll both legs to the next monthly expiration unless temporary-close review takes priority",
        f"Replacement strikes: absolute delta <= {args.target_delta:.2f} (default target)",
        f"DTE > {LONG_REPOSITION_MIN_DTE}: reposition a threatened leg at delta >= {args.threat_delta:.2f}",
        *(
            [f"DTE {EARLY_REPOSITION_MAX_DTE + 1}-{LONG_REPOSITION_MIN_DTE}: no standard early or long reposition rule"]
            if EARLY_REPOSITION_MAX_DTE < LONG_REPOSITION_MIN_DTE
            else []
        ),
        f"DTE {EARLY_REPOSITION_MIN_DTE}-{EARLY_REPOSITION_MAX_DTE}: reposition when a short leg reaches |delta| >= {ALERT_DELTA:.2f}",
        *(
            [f"DTE {ROLL_DTE + 1}-{EARLY_REPOSITION_MIN_DTE - 1}: no standard early reposition rule"]
            if ROLL_DTE < EARLY_REPOSITION_MIN_DTE - 1
            else []
        ),
        f"DTE {ROLL_DTE} or less: roll both legs into the same new expiration before temporary-close review",
        *(
            [f"Risk roll: either leg at |delta| >= {risk_roll_delta:.2f} triggers a roll of both legs to a later monthly expiry."]
            if risk_roll_delta is not None
            else []
        ),
        *(
            [f"Risk reposition: |delta| >= {risk_delta:.2f} at any DTE above {ROLL_DTE}. Roll inside the roll window."]
            if risk_delta is not None
            else []
        ),
        f"REPOSITION: keep the untested leg unchanged when |delta| >= {SINGLE_LEG_KEEP_DELTA_MIN:.2f}; if below, reposition it too toward {LOW_DELTA_REPLACEMENT_TARGET:.2f}",
        f"Low-delta tightening: if both legs are < {ALERT_DELTA:.2f} and one is < {LOW_DELTA_TRIGGER:.2f}, reposition legs < {LOW_DELTA_REPLACE_BELOW:.2f} toward {LOW_DELTA_REPLACEMENT_TARGET:.2f} delta",
        f"HEDGE: spot > {shared_rules.HEDGE_MIN_SPOT:g}, net delta below -0.10 per combo, qualifying call and put deltas, and no IV spike. An opening spread must be at least 25% of its midpoint and combo buyback must exceed 10% of excess liquidity. Buy only toward net delta neutrality.",
        "Existing same-ticker stock positions are included in current delta; if shares are present, the action includes closing them and does not add to the hedge",
        f"Temporary-close review: delta >= {args.close_delta:.2f} and either a strike breach or IV/HV >= {args.vol_spike_ratio:.2f}x",
        "Outside-hours fallback: use IBKR spot and historical volatility for estimated deltas when option Greeks are unavailable",
    ])


def print_block(title: str, lines: Iterable[str]) -> None:
    lines = [str(line) for line in lines]
    width = max(78, len(title) + 6, *(len(line) + 4 for line in lines))
    print("\n+" + "=" * (width - 2) + "+")
    print("|" + f" {title} ".center(width - 2) + "|")
    print("+" + "-" * (width - 2) + "+")
    for line in lines:
        print("| " + line.ljust(width - 4) + " |")
    print("+" + "=" * (width - 2) + "+")


def print_group(
    ib: IB, symbol: str, expiry: str, legs: dict[str, Leg], args: argparse.Namespace,
    stock_positions: Iterable[object] = (), *, account=None, wings=(), has_long_options=False,
) -> None:
    spot, historical_vol = request_underlying(ib, symbol, args)
    ibkr_greeks_available = True
    for leg in (*legs.values(), *wings):
        greeks, premium, mid_price = request_model(ib, leg.contract, args.wait, args.exchange)
        if greeks is None:
            ibkr_greeks_available = False
        leg.delta = float(greeks.delta) if greeks is not None and valid_number(greeks.delta) else estimated_delta(
            leg.contract, spot, historical_vol, args.risk_free_rate
        )
        theta = getattr(greeks, "theta", None)
        set_gamma_vega(leg, greeks)
        leg.theta = float(theta) if valid_number(theta) and theta != -2 else estimated_theta(
            leg.contract, spot, historical_vol, args.risk_free_rate
        )
        leg.implied_volatility = (
            float(greeks.impliedVolatility)
            if greeks is not None and valid_number(getattr(greeks, "impliedVolatility", None))
            else historical_vol
        )
        leg.underlying_price = float(greeks.undPrice) if greeks is not None and valid_number(getattr(greeks, "undPrice", None)) else spot
        leg.premium = premium
        leg.mid_price = mid_price
    rule_decision = decision(
        legs, spot, historical_vol, args.vol_spike_ratio, args.threat_delta,
        args.close_delta, wings=wings
    )
    action = rule_decision.action
    reasons = list(rule_decision.reasons)
    rights_to_replace = list(rule_decision.replacement_rights)
    if not all(is_monthly_expiry(leg.expiry) for leg in legs.values()) and action != "TEMPORARY_CLOSE_REVIEW":
        action = "ROLL"
        rights_to_replace = [right for right in ("P", "C") if right in legs]
        reasons.append("an open leg has a nonmonthly expiration; roll both legs to the next monthly expiration")
    stock_positions = list(stock_positions)
    stock_shares = sum(float(position.position) for position in stock_positions)
    option_multiplier = next((
        int(float(getattr(leg.contract, "multiplier", 100) or 100))
        for leg in legs.values()
        if valid_number(getattr(leg.contract, "multiplier", 100))
        and float(getattr(leg.contract, "multiplier", 100) or 100) > 0
    ), 100)
    stock_delta = stock_shares / option_multiplier
    hedge_close_required = abs(stock_shares) > 1e-9
    if hedge_close_required:
        reasons.append(
            f"existing stock position ({stock_shares:+g} shares) must be closed with the advised option action; do not add to the hedge"
        )
    action_label = f"CLOSE_HEDGE + {action}" if hedge_close_required else action
    action_lines = [
        f"Decision: {action_label} | {symbol} {expiry} | {min(leg.dte for leg in legs.values())} DTE (nearest expiry)",
        f"Position: {combination_name(legs, wings)}",
        f"Spot: {spot:.2f}" if spot is not None else "Spot: unavailable",
    ]
    if not ibkr_greeks_available:
        action_lines.append("Note: IBKR option Greeks unavailable; deltas/IV use an outside-hours historical-volatility estimate.")
    for leg in (*legs.values(), *wings):
        position_delta = signed_short_delta(leg)
        delta = f"{position_delta:+.3f}" if position_delta is not None else "n/a"
        theta = f"{leg.theta:.4f}" if leg.theta is not None else "n/a"
        iv = f"{leg.implied_volatility:.3f}" if leg.implied_volatility is not None else "n/a"
        breach = " BREACH" if leg.quantity < 0 and is_strike_breach(leg, spot) else ""
        side = "Short" if leg.quantity < 0 else "Long"
        action_lines.append(f"{side} {leg.right}: strike {leg.strike:g}, qty {leg.quantity:g}, expiry {leg.expiry}, "
                            f"delta {delta}, theta/day {theta}, IV {iv}{breach}")
    spread = call_spread_greeks(legs["C"], wings)
    if spread:
        action_lines.append(format_call_spread(spread))
    current_delta_sum = combo_position_delta(legs, wings=wings)
    current_theta_sum = combo_greek(legs, "theta", wings=wings)
    action_lines.append(f"Current theta sum/day: {current_theta_sum:.4f}" if current_theta_sum is not None
                        else "Current theta sum/day: unavailable")
    net_current_delta = current_delta_sum + stock_delta if current_delta_sum is not None else None
    if hedge_close_required:
        side = "sell" if stock_shares > 0 else "buy to cover"
        action_lines.append(
            f"Existing stock hedge: {stock_shares:+g} shares (delta {stock_delta:+.3f}); close by {side} {abs(stock_shares):g} shares"
        )
    current_delta_label = (
        "Current position delta sum including stock"
        if hedge_close_required else "Current position delta sum"
    )
    action_lines.append(
        f"{current_delta_label}: {net_current_delta:+.3f}"
        if net_current_delta is not None else f"{current_delta_label}: unavailable"
    )
    if spot is None:
        spot = next((leg.underlying_price for leg in legs.values() if leg.underlying_price is not None), None)
    replacement_by_right = {right: None for right in rights_to_replace}
    replacement_expiry_by_right: dict[str, str | None] = {right: None for right in rights_to_replace}
    contracts_by_expiry = {}
    replacement_quotes_by_right = {}
    shared_roll_expiry = None
    if action == "ROLL":
        latest_current_expiry = max(leg.expiry for leg in legs.values())
        target_expiry = None
        if "risk_roll_delta" in shared_rules.PARAMETERS:
            target_expiry = (date.today() + timedelta(days=shared_rules.ENTRY_DTE)).strftime("%Y%m%d")
        shared_roll_expiry = next_later_expiry(
            ib, symbol, latest_current_expiry, args.exchange, args.currency, target_expiry=target_expiry
        )
    for right in rights_to_replace:
        leg_expiry = legs[right].expiry
        replacement_expiry = (
            shared_roll_expiry if action == "ROLL" else leg_expiry
        )
        if not replacement_expiry:
            continue
        replacement_expiry_by_right[right] = replacement_expiry
        if replacement_expiry not in contracts_by_expiry:
            contracts_by_expiry[replacement_expiry] = actual_contracts(
                ib, symbol, replacement_expiry, args.exchange, args.currency
            )
        contracts = [
            contract for contract in contracts_by_expiry[replacement_expiry]
            if getattr(contract, "right", "").upper() == right
        ]
        quotes = chain_quotes(ib, contracts, args.wait, args.exchange, spot, historical_vol, args.risk_free_rate)
        replacement_quotes_by_right[right] = quotes
        target_delta = replacement_target(legs[right], wings, args.target_delta)
        replacement_by_right[right] = nearest_delta(quotes, right, target_delta, leg=legs[right], wings=wings)
    hedge_shares = 0
    if action in {"ROLL", "REPOSITION"} and not hedge_close_required and not (wings or has_long_options) and account:
        liquidity = account_liquidity_in_currency(ib, account, args.currency)
        hedge = stock_hedge_for_adjustment(legs, replacement_by_right, spot, historical_vol, args, liquidity)
        if hedge is not None:
            hedge_shares, hedge_reasons = hedge
            reasons.append(f"defer the proposed {action.lower()} while its opening spreads are wide")
            reasons.extend(hedge_reasons)
            action = "HEDGE"
            action_lines[0] = (
                f"Decision: HEDGE | {symbol} {expiry} | {min(leg.dte for leg in legs.values())} DTE (nearest expiry)"
            )
    action_lines.extend(f"Reason: {reason}" for reason in reasons)
    current_prices = {
        right: (legs[right].mid_price if legs[right].mid_price is not None else legs[right].premium)
        for right in ("P", "C")
    }
    current_limits = implied_move_limits(spot, current_prices["P"], current_prices["C"])
    current_source = "bid/ask mids" if all(legs[right].mid_price is not None for right in ("P", "C")) else "mid/last/close fallback"
    if current_limits is not None:
        action_lines.append(f"Current implied move limits ({current_source}): {current_limits[0]:.2f} to {current_limits[1]:.2f}")
    else:
        action_lines.append("Current implied move limits: unavailable")
    if action in {"ROLL", "REPOSITION"}:
        for right in ("P", "C"):
            if right not in rights_to_replace:
                leg = legs[right]
                position_delta = signed_short_delta(leg)
                delta_text = f"{position_delta:+.3f}" if position_delta is not None else "n/a"
                action_lines.append(f"Keep {right}: strike {leg.strike:g}, delta {delta_text}, expiry {leg.expiry}")
                continue
            replacement = replacement_by_right.get(right)
            target_delta = replacement_target(legs[right], wings, args.target_delta)
            if replacement is not None:
                replacement_delta = signed_short_delta(legs[right], replacement.delta)
                suggestion = f"Suggested {right}: {float(replacement.contract.strike):g} ({replacement_expiry_by_right[right]}, delta {replacement_delta:+.3f})"
                if replacement.delta_estimated:
                    suggestion += " [estimated delta]"
                replacement_theta = f"{replacement.theta:.4f}" if replacement.theta is not None else "n/a"
                suggestion += f", theta/day {replacement_theta}"
                action_lines.append(suggestion)
            else:
                quotes = replacement_quotes_by_right.get(right, [])
                deltas = [d for quote in quotes if (d := replacement_abs_delta(quote, legs[right], wings)) is not None]
                if not replacement_expiry_by_right[right]:
                    detail = "no eligible monthly expiry"
                elif not quotes:
                    detail = "IBKR returned no listed contracts for this expiry and side"
                elif not deltas:
                    detail = f"no usable deltas for {len(quotes)} listed contracts"
                else:
                    detail = (f"no |delta| <= {target_delta:.2f} among {len(deltas)} usable deltas "
                              f"across {len(quotes)} listed contracts; lowest |delta| {min(deltas):.3f}")
                action_lines.append(f"Suggested {right}: unavailable ({detail})")
    elif action == "HEDGE":
        action_lines.append(f"Suggested hedge: buy {hedge_shares} shares to reduce net combo delta toward zero")

    if action in {"ROLL", "REPOSITION"}:
        action_lines.append(f"Legs to change: {', '.join(rights_to_replace) if rights_to_replace else 'none'}")
        for wing in wings:
            action_lines.append(f"Keep long {wing.right}: strike {wing.strike:g}, qty {wing.quantity:g}, expiry {wing.expiry}")
        new_call = replacement_by_right.get("C")
        if new_call and wings:
            candidate = Leg(new_call.contract, legs["C"].quantity, delta=new_call.delta, theta=new_call.theta)
            set_gamma_vega(candidate, new_call.computation)
            proposed_spread = call_spread_greeks(candidate, wings)
            if proposed_spread:
                action_lines.append("Proposed " + format_call_spread(proposed_spread))
        proposed_delta_sum = combo_position_delta(legs, replacement_by_right, rights_to_replace, wings=wings)
        proposed_delta_label = (
            "Proposed position delta sum after hedge close"
            if hedge_close_required else "Proposed position delta sum"
        )
        action_lines.append(
            f"{proposed_delta_label}: {proposed_delta_sum:+.3f}"
            if proposed_delta_sum is not None else f"{proposed_delta_label}: unavailable"
        )
        proposed_theta_sum = combo_greek(legs, "theta", replacement_by_right, rights_to_replace, wings=wings)
        action_lines.append(
            f"Proposed theta sum/day: {proposed_theta_sum:.4f}" if proposed_theta_sum is not None
            else "Proposed theta sum/day: unavailable"
        )
        proposed_prices = {}
        proposed_source_is_mid = True
        for right in ("P", "C"):
            replacement = replacement_by_right.get(right)
            if right in rights_to_replace:
                proposed_prices[right] = (
                    replacement.mid_price if replacement is not None and replacement.mid_price is not None
                    else (replacement.quote_price if replacement is not None else None)
                )
                proposed_source_is_mid = proposed_source_is_mid and replacement is not None and replacement.mid_price is not None
            else:
                proposed_prices[right] = current_prices[right]
                proposed_source_is_mid = proposed_source_is_mid and legs[right].mid_price is not None
        proposed_limits = implied_move_limits(spot, proposed_prices["P"], proposed_prices["C"])
        proposed_source = "bid/ask mids" if proposed_source_is_mid else "mid/last/close fallback"
        if proposed_limits is not None:
            action_lines.append(f"Proposed implied move limits ({proposed_source}): {proposed_limits[0]:.2f} to {proposed_limits[1]:.2f}")
        else:
            action_lines.append("Proposed implied move limits: unavailable")
    elif hedge_close_required and current_delta_sum is not None:
        action_lines.append(f"Position delta sum after hedge close: {current_delta_sum:+.3f}")
    print_block("ACTION", action_lines)

    if action in {"ROLL", "REPOSITION"}:
        cost_lines = ["Estimated cash flow using bid/ask mids only:"]
        total_cash_flow = 0.0
        estimate_available = True
        for right in rights_to_replace:
            current = legs[right]
            replacement = replacement_by_right.get(right)
            multiplier = int(getattr(current.contract, "multiplier", 100) or 100)
            quantity = abs(current.quantity)
            if current.mid_price is None or replacement is None or replacement.mid_price is None:
                estimate_available = False
                continue
            close_debit = current.mid_price * quantity * multiplier
            open_credit = replacement.mid_price * quantity * multiplier
            leg_cash_flow = open_credit - close_debit
            total_cash_flow += leg_cash_flow
            label = "credit" if leg_cash_flow >= 0 else "debit"
            cost_lines.append(
                f"{right}: close {current.mid_price:.2f} / open {replacement.mid_price:.2f} "
                f"-> {abs(leg_cash_flow):,.2f} {label}"
            )
        if estimate_available:
            label = "credit" if total_cash_flow >= 0 else "debit"
            cost_lines.append(f"Net estimated {label}: {abs(total_cash_flow):,.2f} (contract currency)")
        else:
            cost_lines.append("Net estimate unavailable: IBKR did not provide bid/ask mids for every leg.")
    elif action == "HEDGE":
        cost_lines = [f"Stock hedge notional: {hedge_shares} shares x {spot:.2f} = {hedge_shares * spot:,.2f} (contract currency)"]
    else:
        cost_lines = ["No roll or reposition cost applies to this decision."]
    if hedge_close_required:
        side = "sell" if stock_shares > 0 else "buy to cover"
        if spot is not None:
            cost_lines.append(
                f"Close stock hedge: {side} {abs(stock_shares):g} shares; estimated notional {abs(stock_shares) * spot:,.2f} at spot {spot:.2f}"
            )
        else:
            cost_lines.append(f"Close stock hedge: {side} {abs(stock_shares):g} shares; notional unavailable without spot")
    print_block("COST", cost_lines)


def next_later_expiry(ib: IB, symbol: str, expiry: str, exchange: str, currency: str,
                      *, target_expiry: str | None = None) -> str | None:
    underlying = Stock(symbol, "SMART", currency)
    qualified = ib.qualifyContracts(underlying)
    if not qualified:
        return None
    definitions = ib.reqSecDefOptParams(symbol, "", "STK", qualified[0].conId)
    expiries = sorted({
        normalize_expiry(exp)
        for definition in definitions
        for exp in definition.expirations
        if is_monthly_expiry(normalize_expiry(exp))
    })
    return next((exp for exp in expiries if exp > expiry and (target_expiry is None or exp >= target_expiry)), None)


def main() -> int:
    args = parse_args()
    print_rules(args)
    ib = connect(args)
    try:
        portfolio_positions = ib.positions()
        option_positions = fetch_option_positions(ib, args.symbol, portfolio_positions)
        if not option_positions:
            print("No short call/put positions were found in the connected IBKR portfolio.")
            return 0
        groups = defaultdict(list)
        for position in option_positions:
            contract = position.contract
            multiplier = getattr(contract, "multiplier", None)
            size = float(multiplier) if valid_number(multiplier) and float(multiplier) > 0 else 100.0
            groups[(position.account, contract.symbol.upper(), contract.currency,
                    getattr(contract, "tradingClass", ""), size)].append(position)
        for (account, symbol, currency, _, _), positions in sorted(groups.items()):
            scope = [position for position in portfolio_positions
                     if position.account == account and position.contract.currency == currency]
            group_args = copy.copy(args)
            group_args.currency = currency
            shorts = [p for p in positions if p.position < 0]
            pairs = list(option_pairs(shorts))
            wings = match_wings(pairs, [p for p in positions if p.position > 0])
            for index, (_, expiry, legs) in enumerate(pairs):
                print_group(ib, symbol, expiry, legs, group_args, fetch_stock_positions(scope, symbol),
                            account=account, wings=wings[index], has_long_options=len(positions) > len(shorts))
            if len(shorts) > 2 * len(pairs):
                print(f"\n{symbol}: skipped unmatched short legs (both a short put and short call are required)")
        return 0
    finally:
        ib.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
