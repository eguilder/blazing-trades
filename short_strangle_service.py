#!/usr/bin/env python3
"""Serve a read-only short-strangle dashboard on the local machine."""

import argparse
import asyncio
import json
import logging
import math
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace
from typing import Iterable

from flask import Flask, Response, abort, jsonify, render_template, request

# The spot-check module sets up the asyncio event loop required by ib_insync.
import short_strangle_spot_check as check
from ib_insync import ComboLeg, Contract, MarketOrder, RequestError
from ibkr_connection import ClientIdInUseError, connect_with_client_id_retry, preferred_client_id
from ibkr_option_greeks import extrinsic_premium, option_premium, safe_int


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DELTA_LEVELS = (0.05, 0.10, 0.20, 0.25, 0.40)
NORMAL = NormalDist()
LOGGER = logging.getLogger(__name__)
PORTFOLIO_WAIT = 20
RULESET_CACHE_TTL = 15 * 60
OPTION_MODEL_GRACE = 2.0
WIDE_OPTION_SPREAD = 0.50
MAX_ROLL_DTE = 60
MARGIN_PREVIEW_TIMEOUT = 8


def add_spot_check_arguments(parser: argparse.ArgumentParser, default_ruleset: Path) -> None:
    parser.add_argument("--ruleset", type=Path, default=default_ruleset, help="Path to the ruleset JSON to use")
    parser.add_argument("--symbol", help="Only inspect this underlying; default is all portfolio underlyings")
    parser.add_argument("--host", default=check.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=check.DEFAULT_PORT)
    parser.add_argument("--client-id", type=int,
                        default=preferred_client_id("IB_STRANGLE_SERVICE_CLIENT_ID"),
                        help="First IBKR client ID to try (default: %(default)s)")
    parser.add_argument("--exchange", default=check.DEFAULT_EXCHANGE, help="Option exchange fallback")
    parser.add_argument("--stock-exchange", default=check.DEFAULT_STOCK_EXCHANGE)
    parser.add_argument("--currency", default=check.DEFAULT_CURRENCY)
    parser.add_argument("--market-data-type", type=int, choices=(1, 2, 3, 4), default=check.DEFAULT_MARKET_DATA_TYPE,
                        help="1 live, 2 frozen, 3 delayed, 4 delayed-frozen (default: %(default)s)")
    parser.add_argument("--wait", type=float, default=check.DEFAULT_WAIT, help="Seconds to wait for each model quote")
    parser.add_argument("--target-delta", type=float)
    parser.add_argument("--threat-delta", type=float)
    parser.add_argument("--close-delta", type=float)
    parser.add_argument("--vol-spike-ratio", type=float,
                        help="IV/HV ratio treated as a volatility spike")
    parser.add_argument("--hedge-max-call-delta", type=float,
                        help="Upper call delta for the HEDGE alternative")
    parser.add_argument("--risk-free-rate", type=float, default=0.05,
                        help="Annualized rate used for the fallback model and dial delta markers")


def load_spot_check_rules(args: argparse.Namespace, path: Path) -> argparse.Namespace:
    config = argparse.Namespace(**vars(args))
    config.ruleset = path
    parameters = check.activate_ruleset(path)["parameters"]
    for destination, env_var, parameter in (
        ("target_delta", "IB_STRANGLE_TARGET_DELTA", "replacement_delta"),
        ("threat_delta", "IB_STRANGLE_THREAT_DELTA", "threat_delta"),
        ("close_delta", "IB_STRANGLE_CLOSE_DELTA", "close_review_delta"),
        ("vol_spike_ratio", "IB_STRANGLE_VOL_RATIO", "vol_spike_ratio"),
        ("hedge_max_call_delta", "IB_STRANGLE_HEDGE_MAX_CALL_DELTA", "hedge_max_call_delta"),
    ):
        if getattr(config, destination) is None:
            value = os.environ.get(env_var, parameters[parameter])
            try:
                setattr(config, destination, float(value))
            except ValueError as exc:
                raise ValueError(f"{env_var} must be a number") from exc
    return config


def data_files(extension):
    data_root = DATA_DIR.resolve()
    for path in sorted(DATA_DIR.rglob(f"*{extension}")):
        try:
            resolved = path.resolve()
            if resolved.is_relative_to(data_root) and resolved.is_file():
                yield path.relative_to(DATA_DIR).as_posix(), resolved
        except (OSError, RuntimeError):
            continue


def available_rulesets(startup=None):
    paths = {}
    for key, path in data_files(".json"):
        try:
            ruleset = check.shared_rules.load_ruleset(path)
        except (OSError, ValueError, RuntimeError):
            continue
        name = ruleset.get("name")
        paths[key] = (path, (name.strip() or key) if isinstance(name, str) else key)
    if startup is None:
        return paths, None
    default_key = next((key for key, (path, _) in paths.items() if path == startup), None)
    if default_key is None:
        default_key = "@startup"
        paths[default_key] = (startup, startup.name)
    return paths, default_key


def ticker_ruleset(symbol, rulesets, default):
    ticker = symbol.casefold()
    for key, (path, name) in rulesets.items():
        stem = path.stem.casefold()
        if (name.casefold().split(maxsplit=1)[0] == ticker or stem == ticker
                or stem.startswith(ticker + "_") or stem == f"short_strangle_rules_{ticker}"):
            return key
    return default


def historical_csvs():
    files = {}
    for key, path in data_files(".csv"):
        try:
            with path.open(encoding="utf-8-sig") as source:
                header = {field.strip().lower() for field in source.readline().split(",")}
        except (OSError, UnicodeError):
            continue
        if {"timestamp", "open", "high", "low", "close"}.issubset(header):
            files[key] = path
    return files


@dataclass
class DashboardLeg(check.Leg):
    delta_estimated: bool = False
    theta_estimated: bool = False
    iv_source: str | None = None
    fallback_volatility: float | None = None
    bid: float | None = None
    ask: float | None = None


def greek_value(greeks: object | None, name: str) -> float | None:
    value = getattr(greeks, name, None)
    if not check.valid_number(value) or abs(float(value)) >= 1e100:
        return None
    value = float(value)
    if name in {"impliedVol", "undPrice"} and value <= 0:
        return None
    if name == "delta" and abs(value) > 1:
        return None
    if name == "theta" and value == -2:
        return None
    if name in {"gamma", "vega", "optPrice"} and value < 0:
        return None
    return value


@dataclass
class DashboardChainQuote(check.ChainQuote):
    theta_estimated: bool = False


def relative_spread(quote) -> float | None:
    """Full spread as a fraction of the midpoint of a positive, uncrossed market."""
    bid, ask = check.bid_ask_prices(quote)
    if bid is None or ask is None or bid <= 0:
        return None
    return (ask - bid) / ((bid + ask) / 2)


def option_computation(ticker, calculated=None):
    """Read individual fields because IBKR computation ticks may be partial."""
    feeds = [(getattr(ticker, name, None), source) for name, source in (
        ("modelGreeks", "IBKR model"), ("lastGreeks", "IBKR last"),
        ("bidGreeks", "IBKR bid"), ("askGreeks", "IBKR ask"),
    )]
    feeds.append((calculated, "IBKR calculation from bid/ask midpoint"))
    values = {}
    for name in ("delta", "theta", "gamma", "vega", "impliedVol", "undPrice", "optPrice"):
        for computation, source in feeds:
            value = greek_value(computation, name)
            if value is not None:
                values[name] = value
                if name == "impliedVol":
                    values["iv_source"] = source
                break
    return SimpleNamespace(**values)


def option_market_contract(contract, exchange):
    requested = check.market_contract(contract, exchange)
    if requested.conId and requested.currency == "USD" and exchange == "SMART":
        requested.exchange = "SMART"
    return requested


def complete_computation(ib, contract, greeks, midpoint, spot, exchange):
    if all(greek_value(greeks, field) is not None for field in ("impliedVol", "delta", "theta", "gamma", "vega")):
        return greeks
    if midpoint is None or midpoint <= 0 or spot is None or spot <= 0:
        return greeks
    intrinsic = max(0, spot - contract.strike if contract.right.upper() == "C" else contract.strike - spot)
    if midpoint <= intrinsic:
        return greeks
    try:
        calculated = ib.calculateImpliedVolatility(option_market_contract(contract, exchange), midpoint, spot)
    except Exception:
        if not ib.isConnected():
            raise
        LOGGER.debug("IBKR midpoint calculation failed for %s", contract.localSymbol, exc_info=True)
        return greeks
    enriched = option_computation(SimpleNamespace(), calculated)
    return SimpleNamespace(**(vars(enriched) | vars(greeks)))


def apply_option_greeks(option, greeks, spot, historical_vol, rate):
    option.implied_volatility = greek_value(greeks, "impliedVol")
    volatility = option.implied_volatility or historical_vol
    option.delta = greek_value(greeks, "delta")
    option.theta = greek_value(greeks, "theta")
    option.delta_estimated = option.delta is None
    option.theta_estimated = option.theta is None
    if option.delta_estimated:
        option.delta = check.estimated_delta(option.contract, spot, volatility, rate)
    if option.theta_estimated:
        option.theta = check.estimated_theta(option.contract, spot, volatility, rate)
    option.delta_estimated &= option.delta is not None
    option.theta_estimated &= option.theta is not None


def quote_replacement_batch(ib, batch, args, spot, historical_vol):
    subscriptions = []
    try:
        for contract in batch:
            contract = option_market_contract(contract, args.exchange)
            subscriptions.append((contract, ib.reqMktData(contract, "100,101,104,106", False, False)))
        deadline = time.monotonic() + args.wait
        prefer_model_until = time.monotonic() + min(args.wait, OPTION_MODEL_GRACE)
        while time.monotonic() < deadline:
            if all(hasattr(greeks, "delta") and hasattr(greeks, "impliedVol")
                   for greeks in (option_computation(ticker) for _, ticker in subscriptions)) and (
                        time.monotonic() >= prefer_model_until or all(
                            greek_value(getattr(ticker, "modelGreeks", None), "impliedVol") is not None
                            and relative_spread(ticker) is not None
                            for _, ticker in subscriptions)):
                break
            ib.sleep(.25)
        quotes = []
        for contract, ticker in subscriptions:
            greeks = option_computation(ticker)
            bid, ask = check.bid_ask_prices(ticker)
            quote = DashboardChainQuote(contract, None, None, None, check.bid_ask_mid(ticker),
                                        option_premium(ticker, greeks), bid=bid, ask=ask, computation=greeks)
            apply_option_greeks(quote, greeks, spot, historical_vol, args.risk_free_rate)
            quotes.append(quote)
        return quotes
    finally:
        for contract, _ in subscriptions:
            ib.cancelMktData(contract)


@dataclass
class GroupReview:
    spot: float | None
    historical_vol: float | None
    action: str
    reasons: list[str]
    stock_shares: float
    hedge_shares: int
    replacements: dict[str, check.ChainQuote | None]
    replacement_issues: dict[str, str]
    wings: list[DashboardLeg] = field(default_factory=list)
    init_margin_change: float | None = None
    margin_preview_issue: str = ""
    hold_checks: tuple = ()
    hold_hedges: dict = field(default_factory=dict)
    reason_alerts: dict[str, bool] = field(default_factory=dict)

    @property
    def trade_shares(self) -> float:
        return 0 if self.action == "NO_TRADE" else self.hedge_shares - self.stock_shares

    @property
    def action_label(self) -> str:
        if self.stock_shares and self.action != "NO_TRADE":
            return f"CLOSE_HEDGE + {self.action}"
        return self.action


def request_position_quote(ib, leg, args, cache, progress):
    con_id = getattr(leg.contract, "conId", 0)
    key = ("position quote", con_id)
    if con_id and key in cache:
        return cache[key]
    progress(f"Requesting {leg.symbol} {leg.expiry} {leg.right} {leg.strike:g} quote")
    contract = option_market_contract(leg.contract, args.exchange)
    if not con_id:
        qualified = ib.qualifyContracts(contract)
        if qualified:
            contract = qualified[0]
    ticker = ib.reqMktData(contract, "100,101,104,106", False, False)
    try:
        deadline = time.monotonic() + args.wait
        prefer_model_until = time.monotonic() + min(args.wait, OPTION_MODEL_GRACE)
        while True:
            greeks = option_computation(ticker)
            ready = all(hasattr(greeks, name) for name in ("impliedVol", "delta", "theta", "gamma", "vega"))
            model_ready = greek_value(getattr(ticker, "modelGreeks", None), "impliedVol") is not None
            now = time.monotonic()
            if leg.quantity > 0:
                quote_ready = option_premium(ticker) is not None
                greeks_ready = hasattr(greeks, "delta") and hasattr(greeks, "theta")
            else:
                quote_ready = relative_spread(ticker) is not None
                greeks_ready = ready and (model_ready or now >= prefer_model_until)
            if (quote_ready and greeks_ready) or now >= deadline:
                break
            ib.sleep(0.25)
        result = (greeks, option_premium(ticker, greeks), check.bid_ask_mid(ticker), *check.bid_ask_prices(ticker))
        if con_id:
            cache[key] = result
        return result
    finally:
        ib.cancelMktData(contract)


def review_group(
    ib: check.IB, symbol: str, legs: dict[str, DashboardLeg], args: argparse.Namespace,
    stock_positions: Iterable[object] = (), *, account=None, wings=(), progress=None, cache=None,
) -> GroupReview:
    if progress is None:
        progress = LOGGER.debug
    if cache is None:
        cache = {}
    underlying_key = ("underlying", symbol, args.currency)
    if underlying_key not in cache:
        progress(f"Requesting {symbol} underlying price and historical volatility")
        cache[underlying_key] = check.request_underlying(ib, symbol, args)
    spot, historical_vol = cache[underlying_key]
    for leg in legs.values():
        greeks, premium, mid_price, leg.bid, leg.ask = request_position_quote(ib, leg, args, cache, progress)
        leg.underlying_price = greek_value(greeks, "undPrice") or spot
        greeks = complete_computation(ib, leg.contract, greeks, mid_price, leg.underlying_price, args.exchange)
        apply_option_greeks(leg, greeks, spot or leg.underlying_price, historical_vol, args.risk_free_rate)
        leg.iv_source = getattr(greeks, "iv_source", None)
        leg.fallback_volatility = historical_vol
        leg.premium = premium
        leg.mid_price = mid_price
        leg.gamma = greek_value(greeks, "gamma")
        leg.vega = greek_value(greeks, "vega")

    for wing in wings:
        greeks = None
        try:
            greeks, wing.premium, wing.mid_price, wing.bid, wing.ask = request_position_quote(
                ib, wing, args, cache, progress
            )
        except Exception:
            if not ib.isConnected():
                raise
            LOGGER.exception("Wing quote unavailable for %s %s %s %g",
                             wing.symbol, wing.expiry, wing.right, wing.strike)
        apply_option_greeks(wing, greeks, spot or greek_value(greeks, "undPrice"), historical_vol, args.risk_free_rate)
        wing.gamma = greek_value(greeks, "gamma")
        wing.vega = greek_value(greeks, "vega")
        wing.iv_source = getattr(greeks, "iv_source", None)

    def replacement_quotes(right, expiry, current_spot, *, outside=None):
        chain_key = ("contracts", symbol, args.currency, expiry)
        if chain_key not in cache:
            progress(f"Looking up {symbol} {expiry} option contracts")
            cache[chain_key] = check.actual_contracts(
                ib, symbol, expiry, args.exchange, args.currency
            )
        quote_key = (chain_key, right, current_spot, historical_vol, outside)
        if quote_key not in cache:
            contracts = [contract for contract in cache[chain_key] if contract.right.upper() == right]
            if outside is not None:
                contracts = [c for c in contracts if (c.strike > outside if right == "C" else c.strike < outside)]
            batch_size = check.CHAIN_QUOTE_BATCH_SIZE
            batches = math.ceil(len(contracts) / batch_size)
            quotes = []
            for index in range(batches):
                batch = contracts[index * batch_size:(index + 1) * batch_size]
                progress(f"Quoting {symbol} {expiry} {right} strikes · batch {index + 1}/{batches}")
                result = quote_replacement_batch(ib, batch, args, current_spot, historical_vol)
                LOGGER.debug("Batch returned %d IBKR deltas, %d estimated deltas, %d missing",
                             sum(q.delta is not None and not q.delta_estimated for q in result),
                             sum(q.delta_estimated for q in result),
                             sum(q.delta is None for q in result))
                quotes.extend(result)
            cache[quote_key] = quotes
        return cache[quote_key]

    def later_expiry(expiry, target):
        key = ("roll expiry", symbol, args.currency, expiry, target)
        if key not in cache:
            progress(f"Looking up {symbol} monthly expiries after {expiry}")
            cache[key] = check.next_later_expiry(
                ib, symbol, expiry, args.exchange, args.currency, target_expiry=target
            )
        return cache[key]

    def refine_replacement(quote, current_spot):
        greeks = quote.computation
        quote.computation = complete_computation(
            ib, quote.contract, greeks, quote.mid_price,
            greek_value(greeks, "undPrice") or current_spot, args.exchange,
        )
        apply_option_greeks(quote, quote.computation, current_spot, historical_vol, args.risk_free_rate)

    def hedge_quotes(right, expiry, current_spot):
        return replacement_quotes(right, expiry, current_spot, outside=legs[right].strike)

    liquidity_key = ("hedge liquidity", account, args.currency)
    if liquidity_key not in cache:
        cache[liquidity_key] = check.account_liquidity_in_currency(ib, account, args.currency)
    return propose_trade(legs, spot, historical_vol, args, stock_positions, later_expiry,
                         replacement_quotes, refine_replacement, wings=wings,
                         excess_liquidity=cache[liquidity_key], hedge_quotes=hedge_quotes)


def net_share_delta(options, shares=0):
    total = shares
    for leg in options:
        if not check.valid_number(leg.delta):
            return None
        total += leg.delta * leg.quantity * multiplier(leg.contract)
    return total


def hold_hedges(legs, wings, spot, quotes_for):
    """Independent alternatives to HOLD, each measured against the current position."""
    net = net_share_delta((*legs.values(), *wings))
    if net is None or abs(net) < 1e-9:
        return {}
    alternatives = {}
    shares = round(-net)
    if abs(net + shares) < abs(net):
        alternatives["shares"] = {"quantity": shares, "after": net + shares}
    right = "C" if net < 0 else "P"
    short = legs[right]
    try:
        quotes = quotes_for(right, short.expiry, spot) if quotes_for else ()
    except Exception:
        LOGGER.warning("Hedge chain unavailable for %s %s", short.symbol, short.expiry, exc_info=True)
        alternatives["optionIssue"] = "Option chain unavailable."
        quotes = ()
    direction = 1 if right == "C" else -1
    best = None
    for quote in quotes:
        contract = quote.contract
        spread = relative_spread(quote)
        if (spread is None or not check.valid_number(quote.delta) or not 0 < direction * quote.delta <= 1
                or contract.right != right or contract.symbol != short.symbol
                or contract.currency != short.contract.currency
                or (short.contract.tradingClass and contract.tradingClass != short.contract.tradingClass)
                or check.normalize_expiry(contract.lastTradeDateOrContractMonth) != short.expiry
                or multiplier(contract) != multiplier(short.contract)
                or direction * (contract.strike - short.strike) <= 0):
            continue
        per_contract = quote.delta * multiplier(contract)
        quantity = min(int(abs(short.quantity)), max(1, round(-net / per_contract)))
        after = net + quantity * per_contract
        if not quantity or abs(after) >= abs(net) - 1e-9:
            continue
        mid = (quote.bid + quote.ask) / 2
        rank = (round(abs(after), 9), spread, quantity * mid)
        if best is None or rank < best:
            best = rank
            alternatives["option"] = {
                "right": right, "strike": contract.strike, "expiry": check.parse_expiry(short.expiry).isoformat(),
                "quantity": quantity, "after": after, "delta": quote.delta, "estimated": quote.delta_estimated,
                "bid": quote.bid, "ask": quote.ask, "mid": mid,
                "bidDebit": quote.bid * multiplier(contract) * quantity,
                "wide": spread > WIDE_OPTION_SPREAD,
            }
    return alternatives


def propose_trade(legs, spot, historical_vol, args, stock_positions, later_expiry, replacement_quotes,
                  refine_replacement=None, *, wings=(), excess_liquidity=None, hedge_quotes=None):
    if not check.valid_number(spot) or spot <= 0:
        spot = next((leg.underlying_price for leg in legs.values()
                     if check.valid_number(leg.underlying_price) and leg.underlying_price > 0), None)
    rule_decision = check.decision(
        legs, spot, historical_vol, args.vol_spike_ratio, args.threat_delta,
        args.close_delta, wings=wings
    )
    action = rule_decision.action
    reasons = list(rule_decision.reasons)
    rights_to_replace = list(rule_decision.replacement_rights)
    if not all(check.is_monthly_expiry(leg.expiry) for leg in legs.values()) and action != "TEMPORARY_CLOSE_REVIEW":
        action = "ROLL"
        rights_to_replace = [right for right in ("P", "C") if right in legs]
        reasons.append("an open leg has a nonmonthly expiration; roll both legs to the next monthly expiration")
    stock_shares = sum(float(position.position) for position in stock_positions)
    if abs(stock_shares) <= 1e-9:
        stock_shares = 0.0
    replacements = {}
    replacement_issues = {}
    shared_roll_expiry = None
    if action == "ROLL":
        today = date.today()
        cutoff = today + timedelta(days=MAX_ROLL_DTE)
        latest = max(check.parse_expiry(leg.expiry) for leg in legs.values())
        target_expiry = None
        if "risk_roll_delta" in check.shared_rules.PARAMETERS:
            target_expiry = (today + timedelta(days=check.shared_rules.ENTRY_DTE)).strftime("%Y%m%d")
        if latest < cutoff:
            shared_roll_expiry = later_expiry(latest.strftime("%Y%m%d"), target_expiry)
        if not shared_roll_expiry or check.parse_expiry(shared_roll_expiry) > cutoff:
            reason = (f"Both legs must roll past {latest}. No eligible monthly expiry "
                      f"fits the {MAX_ROLL_DTE} DTE limit (through {cutoff}).")
            return GroupReview(spot, historical_vol, "NO_TRADE", [reason, *reasons], stock_shares, 0,
                               {}, {}, wings=list(wings), reason_alerts=dict(rule_decision.reason_alerts))
    for right in rights_to_replace:
        leg = legs[right]
        replacement_expiry = shared_roll_expiry if action == "ROLL" else leg.expiry
        quotes = replacement_quotes(right, replacement_expiry, spot)
        if action == "ROLL":
            quotes = [quote for quote in quotes
                      if check.normalize_expiry(quote.contract.lastTradeDateOrContractMonth) == shared_roll_expiry]
        target_delta = check.replacement_target(leg, wings, args.target_delta)
        eligible = [quote for quote in quotes if relative_spread(quote) is not None]
        replacement = check.nearest_delta(eligible, right, target_delta, leg=leg, wings=wings)
        if replacement is not None and refine_replacement:
            refine_replacement(replacement, spot)
            refined = check.replacement_abs_delta(replacement, leg, wings)
            if refined is None or refined > target_delta + 1e-9:
                replacement = check.nearest_delta(
                    (quote for quote in eligible if not quote.delta_estimated), right, target_delta,
                    leg=leg, wings=wings,
                )
                if replacement is not None:
                    refine_replacement(replacement, spot)
                    refined = check.replacement_abs_delta(replacement, leg, wings)
                    if refined is None or refined > target_delta + 1e-9:
                        replacement = None
        if replacement is not None:
            replacements[right] = replacement
            continue
        closest = check.nearest_delta(quotes, right, target_delta, leg=leg, wings=wings)
        if closest is not None and relative_spread(closest) is None:
            replacement_issues[right] = (
                f"{check.parse_expiry(replacement_expiry)} strike {closest.contract.strike:g} has no valid bid/ask quote. "
                "No other strike within the delta limit has a valid quote."
            )
            continue
        deltas = [d for quote in quotes if (d := check.replacement_abs_delta(quote, leg, wings)) is not None]
        if not quotes:
            detail = "IBKR returned no listed contracts for this expiry and side"
        elif not deltas:
            detail = f"no usable deltas for {len(quotes)} listed contracts"
        else:
            detail = (f"no |delta| <= {target_delta:.2f} among {len(deltas)} usable deltas "
                      f"across {len(quotes)} listed contracts; lowest |delta| {min(deltas):.3f}")
        replacement_issues[right] = detail
    hedge_shares = 0
    if action in {"ROLL", "REPOSITION"} and not stock_shares and not replacement_issues:
        hedge = check.stock_hedge_for_adjustment(
            legs, replacements, spot, historical_vol, args, excess_liquidity, wings=wings
        )
        if hedge is not None:
            hedge_shares, hedge_reasons = hedge
            reasons.append(f"defer the proposed {action.lower()} while its opening spreads are wide")
            reasons.extend(hedge_reasons)
            action = "HEDGE"
            replacements = {}
    for right in replacements:
        if relative_spread(legs[right]) is None:
            replacement_issues[right] = f"current strike {legs[right].strike:g} has no valid bid/ask quote."
    if replacement_issues:
        reasons.insert(0, f"{action.title()} skipped because one or more legs cannot be replaced.")
        action = "NO_TRADE"
        replacements = {}
    elif stock_shares:
        reasons.append(
            f"existing stock position ({stock_shares:+g} shares) must be closed with the advised option action; do not add to the hedge"
        )
    alerted_hold = action == "HOLD" and not stock_shares and rule_decision.hold_alert
    alternatives = {}
    if alerted_hold:
        alternatives = hold_hedges(legs, wings, spot, hedge_quotes or replacement_quotes)
    return GroupReview(
        spot, historical_vol, action, reasons, stock_shares, hedge_shares,
        replacements, replacement_issues, wings=list(wings),
        hold_checks=rule_decision.hold_checks if alerted_hold else (),
        hold_hedges=alternatives,
        reason_alerts=dict(rule_decision.reason_alerts),
    )


def broker_amount(value):
    # IBKR can return an empty string or an unset-double sentinel for missing amounts.
    return float(value) if check.valid_number(value) and abs(float(value)) < 1e100 else None


def account_excess_liquidity(ib, account):
    try:
        summary = ib.accountSummary(account or "")
    except Exception:
        LOGGER.warning("Could not read IBKR excess liquidity", exc_info=True)
        return []
    return [
        {"account": row.account, "value": amount, "currency": row.currency}
        for row in summary
        if row.tag == "ExcessLiquidity" and (amount := broker_amount(row.value)) is not None
    ]


async def option_margin_combo(ib, symbol, currency, changes, exchange):
    details_by_leg = await asyncio.gather(*(
        ib.reqContractDetailsAsync(option_market_contract(contract, exchange)) for contract, _ in changes
    ))
    quantities = defaultdict(int)
    routes_by_id = {}
    for details, (_, quantity) in zip(details_by_leg, changes):
        if len(details) != 1 or not details[0].contract.conId:
            raise ValueError("IBKR could not identify every option in the margin preview.")
        detail = details[0]
        con_id = detail.contract.conId
        quantities[con_id] += quantity
        routes_by_id[con_id] = detail.validExchanges.split(",")
    quantities = {con_id: qty for con_id, qty in quantities.items() if qty}
    if not quantities:
        raise ValueError("The proposal makes no net option changes to preview.")
    common_routes = [
        route for route in routes_by_id[next(iter(quantities))]
        if route and route != "SMART" and all(route in routes_by_id[con_id] for con_id in quantities)
    ]
    if not common_routes:
        raise ValueError("IBKR did not list a common direct exchange for this combo’s margin preview.")
    route = exchange if exchange in common_routes else common_routes[0]
    size = math.gcd(*quantities.values())
    combo = Contract(secType="BAG", symbol=symbol, currency=currency, exchange=route, comboLegs=[
        ComboLeg(conId=con_id, ratio=abs(qty) // size, action="BUY" if qty > 0 else "SELL", exchange=route)
        for con_id, qty in quantities.items()
    ])
    return combo, "BUY", size


def preview_initial_margin(ib, account, symbol, currency, legs, review, stock_positions, args):
    shares = review.trade_shares
    if review.replacement_issues or not (review.replacements or shares):
        return
    if review.replacements and shares:
        review.margin_preview_issue = "IBKR does not support TWS margin previews for mixed stock and option combos."
        return

    async def preview():
        if shares:
            if len(stock_positions) > 1:
                raise ValueError("The proposal spans multiple stock contracts.")
            contract = (check.market_contract(stock_positions[0].contract, args.stock_exchange)
                        if stock_positions else check.Stock(symbol, args.stock_exchange, currency))
            action, quantity = ("BUY" if shares > 0 else "SELL"), abs(shares)
        else:
            changes = []
            for right, replacement in review.replacements.items():
                leg = legs[right]
                if not leg.quantity or int(leg.quantity) != leg.quantity:
                    raise ValueError("IBKR requires whole option contracts for this margin preview.")
                changes.extend(((leg.contract, -int(leg.quantity)), (replacement.contract, int(leg.quantity))))
            contract, action, quantity = await option_margin_combo(ib, symbol, currency, changes, args.exchange)
        # A blank TIF makes TWS apply its preset and emit warning 10349.
        order = MarketOrder(action, quantity, account=account, tif="DAY", whatIf=True)
        return await ib.whatIfOrderAsync(contract, order)

    raise_request_errors = ib.RaiseRequestErrors
    try:
        ib.RaiseRequestErrors = True
        state = ib.run(asyncio.wait_for(preview(), MARGIN_PREVIEW_TIMEOUT))
        review.init_margin_change = broker_amount(getattr(state, "initMarginChange", None))
    except ValueError as exc:
        review.margin_preview_issue = str(exc)
    except RequestError as exc:
        review.margin_preview_issue = f"IBKR rejected the preview ({exc.code}). {exc.message}"
    except Exception:
        LOGGER.warning("IBKR initial margin preview failed for %s", symbol, exc_info=True)
    finally:
        ib.RaiseRequestErrors = raise_request_errors
    if review.init_margin_change is None and not review.margin_preview_issue:
        review.margin_preview_issue = "IBKR did not return an initial margin change for this preview."


def multiplier(contract):
    value = getattr(contract, "multiplier", None)
    return float(value) if check.valid_number(value) and float(value) > 0 else 100.0


def delta_landmarks(leg, rate):
    """Invert the spot-check's Black–Scholes fallback at fixed expiry and IV."""
    volatility = leg.implied_volatility or leg.fallback_volatility
    if not volatility or volatility <= 0 or leg.strike <= 0:
        return []
    years = max(leg.dte, 1) / 365
    return [
        {
            "delta": level,
            "spot": leg.strike * math.exp(
                NORMAL.inv_cdf(1 - level if leg.right == "P" else level)
                * volatility * math.sqrt(years)
                - (rate + 0.5 * volatility**2) * years
            ),
        }
        for level in DELTA_LEVELS
    ]


def leg_details(leg, spot, rate, change):
    return {
        "contractId": getattr(leg.contract, "conId", 0),
        "right": leg.right,
        "strike": leg.strike,
        "expiry": check.parse_expiry(leg.expiry).isoformat(),
        "dte": leg.dte,
        "quantity": leg.quantity,
        "delta": check.signed_short_delta(leg),
        "deltaEstimated": leg.delta_estimated,
        "theta": leg.theta,
        "thetaEstimated": leg.theta_estimated,
        "gamma": leg.gamma,
        "vega": leg.vega,
        "iv": leg.implied_volatility,
        "ivSource": leg.iv_source,
        "premium": leg.mid_price if leg.mid_price is not None else leg.premium,
        "premiumSource": "Bid/ask mid" if leg.mid_price is not None else "Quote fallback",
        "breached": check.is_strike_breach(leg, spot),
        "landmarks": delta_landmarks(leg, rate),
        "change": change,
    }


def iv_move_bound(leg, spot, standard_deviations=1):
    """Approximate a price bound to this leg's expiration."""
    iv = leg.implied_volatility
    if spot is None or spot <= 0 or iv is None or iv <= 0 or leg.dte == 0:
        return None
    move = standard_deviations * spot * iv * math.sqrt(leg.dte / 365)
    return max(0, spot - move) if leg.right == "P" else spot + move


def position_details(legs, spot, rate, shares, changes, wings=()):
    spread = check.call_spread_greeks(legs["C"], wings)
    if spread:
        components = [legs["C"], *check.call_wings(legs["C"], wings)]
        spread["deltaEstimated"] = any(leg.delta_estimated for leg in components)
        spread["thetaEstimated"] = any(leg.theta_estimated for leg in components)
    prices = [
        leg.mid_price if leg.mid_price is not None else leg.premium
        for leg in legs.values()
    ]
    combo_legs = [*legs.values(), *wings]
    net_delta = net_share_delta(combo_legs, shares)
    time_premiums = []
    for leg in combo_legs:
        quote = leg.premium if leg.premium is not None else leg.mid_price
        premium = extrinsic_premium(quote, spot, leg.strike, leg.right)
        multiplier_value = safe_int(getattr(leg.contract, "multiplier", None), default=100)
        time_premiums.append(None if premium is None else -premium * leg.quantity * multiplier_value)
    combo_premium = sum(time_premiums) if all(premium is not None for premium in time_premiums) else None
    return {
        "legs": [leg_details(legs[right], spot, rate, changes.get(right)) for right in ("P", "C")],
        "longLegs": [leg_details(wing, spot, rate, "Keep" if changes else None) for wing in wings],
        "callSpread": spread,
        "strategy": check.combination_name(legs, wings),
        "shares": shares,
        "netDelta": net_delta,
        "comboDelta": net_delta / multiplier(legs["P"].contract) if net_delta is not None else None,
        "thetaSum": check.combo_greek(legs, "theta", wings=wings),
        "comboPremium": combo_premium,
        "premiumWings": [{"right": leg.right, "strike": leg.strike, "quantity": leg.quantity}
                         for leg in wings],
        "move": check.implied_move_limits(spot, *prices),
        "ivMove": [iv_move_bound(legs[right], spot) for right in ("P", "C")],
        "ivMoveTwoSigma": [iv_move_bound(legs[right], spot, 2) for right in ("P", "C")],
    }


def combo_key(account, symbol, currency, legs):
    contracts = [
        [getattr(leg.contract, "conId", 0), leg.right, check.parse_expiry(leg.expiry).isoformat(), leg.strike]
        for leg in (legs["P"], legs["C"])
    ]
    return json.dumps([account, symbol, currency, *contracts], separators=(",", ":"))


def review_details(account, symbol, legs, review, rate):
    updated = dict(legs)
    cash_flows = []
    wide_spreads = []
    changes = {}
    for right, quote in review.replacements.items():
        if quote is None:
            continue
        original = legs[right]
        for side, option in (("Close", original), ("Open", quote)):
            spread = relative_spread(option)
            if spread is not None and spread > WIDE_OPTION_SPREAD and not math.isclose(
                spread, WIDE_OPTION_SPREAD, rel_tol=1e-12
            ):
                wide_spreads.append({"side": side, "right": right, "strike": option.contract.strike,
                                     "spread": spread})
        greeks = getattr(quote, "computation", None)
        updated[right] = DashboardLeg(
            quote.contract, original.quantity, delta=quote.delta, theta=quote.theta,
            implied_volatility=quote.implied_volatility, premium=quote.quote_price,
            mid_price=quote.mid_price, gamma=greek_value(greeks, "gamma"),
            vega=greek_value(greeks, "vega"),
            delta_estimated=quote.delta_estimated,
            theta_estimated=getattr(quote, "theta_estimated", False),
            iv_source=getattr(greeks, "iv_source", None), fallback_volatility=review.historical_vol,
        )
        changes[right] = "Replace"
        if original.mid_price is not None and quote.mid_price is not None:
            cash_flows.append(abs(original.quantity) * (
                quote.mid_price * multiplier(quote.contract)
                - original.mid_price * multiplier(original.contract)
            ))

    proposed = None
    currency = legs["P"].contract.currency
    if not review.replacement_issues and (review.replacements or review.trade_shares):
        shares = review.hedge_shares
        proposed = position_details(updated, review.spot, rate, shares, changes, review.wings)
        for leg in proposed["legs"]:
            leg["change"] = leg["change"] or "Keep"
    return {
        "comboKey": combo_key(account, symbol, currency, legs),
        "account": account,
        "symbol": symbol,
        "currency": currency,
        "spot": review.spot,
        "historicalVol": review.historical_vol,
        "action": review.action_label,
        "holdHedges": review.hold_hedges,
        "reasons": review.reasons,
        "reasonAlerts": [review.reason_alerts.get(reason) for reason in review.reasons],
        "holdChecks": [{"rule": name, "conditions": [{"text": text, "met": met} for text, met in conditions]}
                       for name, conditions in review.hold_checks],
        "current": position_details(legs, review.spot, rate, review.stock_shares, {}, review.wings),
        "proposed": proposed,
        "issues": review.replacement_issues,
        "tradeShares": review.trade_shares,
        "initMarginChange": review.init_margin_change,
        "marginPreviewIssue": review.margin_preview_issue,
        "cashFlow": sum(cash_flows) if cash_flows and len(cash_flows) == len(review.replacements) else None,
        "wideSpreads": wide_spreads,
        "replacementNeeded": bool(review.replacements),
    }


def portfolio_row(position):
    contract = position.contract
    return {
        "account": position.account,
        "symbol": contract.symbol,
        "description": contract.localSymbol or contract.symbol,
        "type": contract.secType,
        "strike": contract.strike if contract.secType in {"OPT", "FOP", "WAR"} else None,
        "currency": contract.currency,
        "quantity": float(position.position),
        "averageCost": float(position.avgCost) if check.valid_number(position.avgCost) else None,
    }


def option_pairs(options):
    return check.option_pairs(options, DashboardLeg)


def match_wings(pairs, long_options):
    return check.match_wings(pairs, long_options, DashboardLeg)


def resolve_combo(target, candidates, other_combos):
    """Keep an exact match, or follow a rolled pair only when its successor is unique."""
    if target in candidates:
        return target
    try:
        parts = json.loads(target)
    except ValueError:
        return None
    if not isinstance(parts, list) or len(parts) != 5:
        return None
    scope = parts[:3]  # account, symbol, currency
    matches = [key for key in candidates if key not in other_combos and json.loads(key)[:3] == scope]
    if len(matches) != 1:
        return None
    return matches[0]


def collect_live(ib, args, progress, publish_positions, *, refresh_positions=False, target_combo=None,
                 select_rules=None, other_combos=()):
    if refresh_positions:
        progress("Requesting current positions from IBKR")
        broker_positions = ib.reqPositions()
    else:
        progress("Reading positions from the IBKR session")
        broker_positions = ib.positions()
    positions = [
        position for position in broker_positions
        if position.position and (not args.account or position.account == args.account)
        and (not args.symbol or position.contract.symbol.upper() == args.symbol.upper())
    ]
    if args.account and args.account not in ib.managedAccounts():
        raise ValueError("The selected account is unavailable on this IBKR connection.")
    rows = [portfolio_row(position) for position in positions] if target_combo is None else []
    LOGGER.debug("Received %d open positions", len(positions))
    if target_combo is None:
        publish_positions(rows)
    cache = {}
    stock = defaultdict(list)
    option_groups = defaultdict(list)
    long_options = defaultdict(list)
    for position in positions:
        contract = position.contract
        underlying = (position.account, contract.symbol.upper(), contract.currency)
        if contract.secType == "STK":
            stock[underlying].append(position)
        if contract.secType == "OPT":
            try:
                check.parse_expiry(contract.lastTradeDateOrContractMonth)
            except ValueError:
                continue
            key = (*underlying, contract.tradingClass, multiplier(contract))
            if position.position < 0:
                option_groups[key].append(position)
            else:
                long_options[key].append(position)

    reviews = []
    reviewed = []
    warnings = []
    unpaired = 0
    pairs_by_group = {key: list(option_pairs(options)) for key, options in sorted(option_groups.items())}
    if target_combo is not None:
        candidates = [combo_key(key[0], symbol, key[2], legs)
                      for key, pairs in pairs_by_group.items() for symbol, _, legs in pairs]
        target_combo = resolve_combo(target_combo, candidates, other_combos)
        if target_combo is None:
            warnings.append("Could not identify a unique current pair for this panel. "
                            "Use Refresh positions to update the portfolio.")
            return {"positions": [], "reviews": [], "warnings": warnings, "unpaired": 0}, []
    for key, pairs in pairs_by_group.items():
        account, _, currency, _, _ = key
        wings_by_pair = match_wings(pairs, long_options.get(key, ()))
        if target_combo is None:
            unpaired += len(option_groups[key]) - 2 * len(pairs)
        for index, (symbol, expiry, legs) in enumerate(pairs):
            combo = combo_key(account, symbol, currency, legs)
            if target_combo is not None and combo != target_combo:
                continue
            progress(f"Reviewing {symbol} · {expiry}")
            try:
                ruleset_key, config = select_rules(combo, symbol) if select_rules else (None, args)
                group_args = argparse.Namespace(**vars(config))
                group_args.currency = currency or args.currency
                stock_positions = stock[(account, symbol, currency)]
                review = review_group(ib, symbol, legs, group_args, stock_positions,
                                      account=account, wings=wings_by_pair[index], progress=progress, cache=cache)
                if review.replacements or review.trade_shares:
                    progress(f"Previewing initial margin for {symbol} · {expiry}")
                    preview_initial_margin(ib, account, symbol, group_args.currency, legs, review, stock_positions,
                                           group_args)
                LOGGER.debug("%s %s decision: %s", symbol, expiry, review.action_label)
                details = review_details(account, symbol, legs, review, group_args.risk_free_rate)
                if ruleset_key is not None:
                    details["rulesetKey"] = ruleset_key
                reviews.append(details)
                reviewed.append((account, symbol, legs, review))
            except Exception as exc:
                if not ib.isConnected():
                    raise ConnectionError("IBKR disconnected during the position review.") from exc
                # Preserve the portfolio and the other reviews on a per-pair data failure.
                warnings.append(f"{symbol} · {expiry} could not be reviewed. See the service log.")
                logging.exception("IBKR review failed for %s %s", symbol, expiry)
    snapshot = {
        "positions": rows,
        "reviews": reviews,
        "warnings": warnings,
        "unpaired": unpaired,
    }
    return snapshot, reviewed


def missing_premiums(reviewed):
    missing = {}
    for _, _, legs, review in reviewed:
        quotes = [(leg, "premium") for leg in (*legs.values(), *review.wings)]
        quotes.extend((quote, "quote_price") for quote in review.replacements.values() if quote is not None)
        for quote, fallback in quotes:
            if quote.mid_price is not None or getattr(quote, fallback) is not None:
                continue
            contract = quote.contract
            key = contract.conId or (contract.symbol, contract.lastTradeDateOrContractMonth,
                                     contract.right, contract.strike, contract.exchange, contract.currency)
            missing.setdefault(key, []).append((quote, fallback))
    return missing


def premium_warnings(missing):
    warnings = []
    for entries in missing.values():
        contract = entries[0][0].contract
        expiry = check.parse_expiry(contract.lastTradeDateOrContractMonth).isoformat()
        side = "call" if contract.right.upper() == "C" else "put"
        warnings.append(f"Missing premium for {contract.symbol} {expiry} {contract.strike:g} {side}.")
    return warnings


def retry_premiums(ib, missing, args, active):
    """Request quote ticks and give bid/ask time to arrive independently of Greeks."""
    fallbacks = {}
    for attempt in range(2):
        pending = list(missing)
        for start in range(0, len(pending), check.CHAIN_QUOTE_BATCH_SIZE):
            if not active() or not ib.isConnected():
                return
            subscriptions = {}
            try:
                for key in pending[start:start + check.CHAIN_QUOTE_BATCH_SIZE]:
                    contract = check.market_contract(missing[key][0][0].contract, args.exchange)
                    if attempt and contract.conId:
                        contract.exchange = args.exchange
                    LOGGER.debug("Retrying premium for %s %s %s %g on %s · attempt %d",
                                 contract.symbol, contract.lastTradeDateOrContractMonth, contract.right,
                                 contract.strike, contract.exchange, attempt + 1)
                    subscriptions[key] = (contract, ib.reqMktData(contract, "", False, False))
                deadline = time.monotonic() + max(1, args.wait)
                while active() and ib.isConnected() and time.monotonic() < deadline:
                    if all(check.bid_ask_mid(ticker) is not None for _, ticker in subscriptions.values()):
                        break
                    ib.sleep(.25)
                for key, (_, ticker) in subscriptions.items():
                    mid = check.bid_ask_mid(ticker)
                    premium = option_premium(ticker, check.available_greeks(ticker))
                    if premium is not None:
                        fallbacks[key] = premium
                    if mid is not None or (attempt and key in fallbacks):
                        for quote, fallback in missing.pop(key):
                            quote.mid_price = mid
                            setattr(quote, fallback, fallbacks.get(key))
            finally:
                if ib.isConnected():
                    for contract, _ in subscriptions.values():
                        ib.cancelMktData(contract)


def collect_demo(args, select_rules=None):
    spot, volatility = 184.72, 0.27
    expiry = check.shared_rules.next_monthly_expiry(date.today() + timedelta(days=29))

    def option(right, strike, expiration):
        return check.Option("DEMO", expiration, strike, right, "SMART",
                            multiplier="100", currency="USD")

    def make_leg(right, strike, delta, mid):
        contract = option(right, strike, expiry.strftime("%Y%m%d"))
        return DashboardLeg(contract, -2, delta=delta, theta=-0.047,
                            implied_volatility=volatility, underlying_price=spot,
                            mid_price=mid, gamma=0.019, vega=0.21, bid=mid - 0.02, ask=mid + 0.02)

    def later_expiry(current, target):
        start = check.parse_expiry(current) + timedelta(days=1)
        if target:
            start = max(start, check.parse_expiry(target))
        return check.shared_rules.next_monthly_expiry(start).strftime("%Y%m%d")

    def replacement_quotes(right, expiration, _):
        strikes = (
            [(160, -0.19), (155, -0.14), (150, -0.09)] if right == "P"
            else [(204, 0.19), (209, 0.14), (215, 0.09)]
        )
        return [check.ChainQuote(option(right, strike, expiration), delta, -0.035, 0.25,
                                 mid_price=mid, delta_estimated=True, bid=mid - 0.02, ask=mid + 0.02)
                for (strike, delta), mid in zip(strikes, (1.92, 1.15, 0.67))]

    legs = {"P": make_leg("P", 165, -0.16, 1.65), "C": make_leg("C", 191, 0.38, 4.65)}
    ruleset_key, args = select_rules(combo_key("Demo", "DEMO", "USD", legs), "DEMO") if select_rules else (None, args)
    review = propose_trade(legs, spot, 0.23, args, (), later_expiry, replacement_quotes)
    details = review_details("Demo", "DEMO", legs, review, args.risk_free_rate)
    if ruleset_key is not None:
        details["rulesetKey"] = ruleset_key
    return {
        "positions": [portfolio_row(SimpleNamespace(account="Demo", contract=leg.contract,
                                                    position=leg.quantity, avgCost=250))
                      for leg in legs.values()],
        "reviews": [details],
        "warnings": [],
        "unpaired": 0,
    }


def create_app(args):
    app = Flask(__name__, static_folder="templates/static", static_url_path="/static")
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    lock = threading.Condition()
    startup = args.ruleset.expanduser().resolve()
    _, default_ruleset = available_rulesets(startup)
    state = {"status": "idle", "message": "", "snapshot": None, "updatedAt": None,
             "ruleset": default_ruleset, "snapshotRuleset": None, "snapshotRulesetKey": None,
             "comboKey": None, "excessLiquidity": [],
             "revision": 0, "positionsPreview": None,
             "premiumWarnings": [], "retryingPremiums": False, "cached": False}
    catalog = {}
    snapshots = {}
    ib = None
    jobs = asyncio.Queue()
    worker_loop = None
    worker_thread = None
    stopping = threading.Event()

    def update_state(**values):
        state.update(**values, revision=state["revision"] + 1)
        lock.notify_all()

    def progress(message):
        LOGGER.debug("%s", message)
        with lock:
            state["message"] = message

    def publish_positions(rows):
        with lock:
            update_state(positionsPreview=rows)

    def live_snapshot(config, target_combo, select_rules, other_combos):
        nonlocal ib
        if ib is None:
            ib = check.IB()
            ib.RequestTimeout = 30
            ib.disconnectedEvent += lambda: LOGGER.debug("IBKR session disconnected")
        for attempt in range(2):
            reusing_session = ib.isConnected()
            if reusing_session:
                LOGGER.debug("Reusing IBKR session for client %s", ib.client.clientId)
            else:
                progress(f"Connecting to IBKR at {config.host}:{config.port} · client {config.client_id}")
                client_id = connect_with_client_id_retry(
                    ib, config.host, config.port, config.client_id, timeout=8, readonly=True
                )
                LOGGER.debug("Connected to IBKR with client ID %s", client_id)
                ib.reqMarketDataType(config.market_data_type)
            try:
                snapshot, reviewed = collect_live(ib, config, progress, publish_positions,
                                                  refresh_positions=reusing_session, target_combo=target_combo,
                                                  select_rules=select_rules, other_combos=other_combos)
                excess_liquidity = account_excess_liquidity(ib, config.account)
                if not ib.isConnected():
                    raise ConnectionError("IBKR disconnected during the refresh.")
                return snapshot, reviewed, excess_liquidity
            except Exception:
                if attempt or ib.isConnected():
                    raise
                progress("IBKR connection dropped · retrying refresh")

    def refresh(key, path, filename, target_combo, rulesets, selections, other_combos):
        started = time.monotonic()
        cache_key = (target_combo, key) if selections is None else (target_combo, key, True)
        try:
            progress(f"Loading ruleset {filename}")
            try:
                config = load_spot_check_rules(args, path)
            except (OSError, ValueError, RuntimeError) as exc:
                app.logger.warning("Could not load ruleset %s: %s", path, exc)
                with lock:
                    update_state(status="error", message=f"Could not load ruleset {filename}.")
                return
            active_key, active_config = key, config

            def select_rules(combo, symbol):
                nonlocal active_key, active_config
                selected = selections.get(combo)
                if selected not in rulesets:
                    selected = ticker_ruleset(symbol, rulesets, key)
                if selected != active_key:
                    active_config = load_spot_check_rules(args, rulesets[selected][0])
                    active_key = selected
                return active_key, active_config

            selector = select_rules if selections is not None else None
            if config.demo:
                snapshot, reviewed = collect_demo(config, selector), []
                excess_liquidity = []
                if target_combo is not None:
                    snapshot["positions"] = []
                    snapshot["reviews"] = [group for group in snapshot["reviews"] if group["comboKey"] == target_combo]
            else:
                snapshot, reviewed, excess_liquidity = live_snapshot(config, target_combo, selector, other_combos)
            # The response identifies the requested panel. Cache the fresh review under its live contracts.
            if target_combo is not None and snapshot["reviews"]:
                cache_key = (snapshot["reviews"][0]["comboKey"], key)
            missing = missing_premiums(reviewed)
            data = dict(status="ready", message="", snapshot=snapshot, snapshotRuleset=filename,
                        snapshotRulesetKey=key,
                        updatedAt=datetime.now(timezone.utc).isoformat(), positionsPreview=None,
                        premiumWarnings=premium_warnings(missing), retryingPremiums=bool(missing))
            expires_at = time.monotonic() + RULESET_CACHE_TTL
            entries = {cache_key: (expires_at, data)}
            if target_combo is None:
                # Seed each combo from the roster while giving it its own cache entry.
                for index, group in enumerate(snapshot["reviews"]):
                    panel_key = group.get("rulesetKey", key)
                    panel_missing = missing_premiums(reviewed[index:index + 1])
                    panel_data = {**data, "snapshot": {"positions": [], "reviews": [group],
                                                       "warnings": [], "unpaired": 0},
                                  "snapshotRulesetKey": panel_key,
                                  "snapshotRuleset": startup.name if panel_key == "@startup" else panel_key,
                                  "premiumWarnings": premium_warnings(panel_missing),
                                  "retryingPremiums": bool(panel_missing)}
                    entries[(group["comboKey"], panel_key)] = (expires_at, panel_data)
            with lock:
                if target_combo is not None and (not snapshot["reviews"] or cache_key[0] != target_combo):
                    for scope in list(snapshots):
                        if scope[0] == target_combo:
                            del snapshots[scope]
                if target_combo is None or snapshot["reviews"]:
                    snapshots.update(entries)
                update_state(**data, cached=False, excessLiquidity=excess_liquidity)
            LOGGER.debug("Refresh finished in %.1fs with %d reviews and %d warnings",
                         time.monotonic() - started, len(snapshot["reviews"]), len(snapshot["warnings"]))
        except Exception as exc:
            app.logger.exception("Portfolio refresh failed")
            if isinstance(exc, (ClientIdInUseError, ValueError)):
                message = str(exc)
            elif isinstance(exc, OSError):
                message = f"IBKR connection failed at {args.host}:{args.port}. Check TWS or Gateway."
            else:
                message = "Portfolio refresh failed. See the service log for details."
            with lock:
                update_state(status="error", message=message)
            return

        if missing:
            def active():
                with lock:
                    return not stopping.is_set() and any(
                        snapshots.get(scope) is entry for scope, entry in entries.items()
                    )

            initial_count = len(missing)
            try:
                retry_premiums(ib, missing, config, active)
            except Exception:
                LOGGER.exception("Background premium retry failed")
            changes = dict(premiumWarnings=premium_warnings(missing), retryingPremiums=False)
            updated_reviews = snapshot["reviews"]
            if len(missing) < initial_count:
                updated_reviews = []
                for group, item in zip(snapshot["reviews"], reviewed):
                    details = review_details(*item, config.risk_free_rate)
                    if "rulesetKey" in group:
                        details["rulesetKey"] = group["rulesetKey"]
                    updated_reviews.append(details)
                changes["snapshot"] = {**snapshot, "reviews": updated_reviews}
                changes["updatedAt"] = datetime.now(timezone.utc).isoformat()
            with lock:
                def update_snapshot(scope, changes):
                    entry = entries[scope]
                    if snapshots.get(scope) is entry:
                        entry[1].update(**changes)
                        state_scope = (target_combo, key) if scope == cache_key else scope
                        if state["status"] == "ready" and (state["comboKey"], state["ruleset"]) == state_scope:
                            update_state(**changes)

                update_snapshot(cache_key, changes)
                if target_combo is None:
                    for index, group in enumerate(updated_reviews):
                        scope = (group["comboKey"], group.get("rulesetKey", key))
                        panel_data = entries[scope][1]
                        if not panel_data["retryingPremiums"]:
                            continue
                        panel_changes = dict(premiumWarnings=premium_warnings(missing_premiums([reviewed[index]])),
                                             retryingPremiums=False)
                        if group != snapshot["reviews"][index]:
                            panel_changes.update(snapshot={**panel_data["snapshot"], "reviews": [group]},
                                                 updatedAt=changes["updatedAt"])
                        update_snapshot(scope, panel_changes)

    def run_worker(loop):
        # Run the event loop while waiting so IBKR can deliver socket and position
        # updates between refreshes. The synchronous IB helpers run on this same thread.
        asyncio.set_event_loop(loop)
        try:
            while (job := loop.run_until_complete(jobs.get())) is not None:
                refresh(*job)
        finally:
            if ib is not None:
                ib.disconnect()
                loop.run_until_complete(asyncio.sleep(0))
            loop.close()
            asyncio.set_event_loop(None)

    def stop_worker():
        stopping.set()
        with lock:
            if worker_loop is None or worker_loop.is_closed():
                return
            worker_loop.call_soon_threadsafe(jobs.put_nowait, None)
        worker_thread.join(timeout=2)

    app.extensions["stop_portfolio_worker"] = stop_worker

    @app.before_request
    def require_loopback_host():
        if request.host.partition(":")[0] not in {"127.0.0.1", "localhost"}:
            abort(400)

    @app.after_request
    def prevent_storage(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def dashboard():
        return render_template("panopticon.html")

    @app.get("/favicon.svg")
    def favicon():
        return app.send_static_file("favicon.svg")

    @app.get("/backtest")
    def backtest_page():
        html = render_template("panopticon_backtest.html")
        return Response(html, mimetype="text/html",
                        headers={"Content-Security-Policy": "frame-ancestors 'self'"})

    @app.get("/api/backtest/<kind>")
    def backtest_data(kind):
        key = request.args.get("key")
        if kind == "catalog":
            rulesets, _ = available_rulesets()
            return jsonify(
                rulesets=[{"key": name, "label": label} for name, (_, label) in rulesets.items()],
                histories=list(historical_csvs()),
            )
        if kind == "rules" and key:
            rulesets, _ = available_rulesets()
            if key in rulesets:
                try:
                    return jsonify(check.shared_rules.load_ruleset(rulesets[key][0]))
                except (OSError, ValueError, RuntimeError):
                    return jsonify(error="Could not read the selected ruleset."), 400
        if kind == "history" and key:
            path = historical_csvs().get(key)
            if path is not None:
                try:
                    return Response(path.read_text(encoding="utf-8-sig"), mimetype="text/csv")
                except (OSError, UnicodeError):
                    return jsonify(error="Could not read the selected history."), 400
        return jsonify(error="The requested data file is unavailable."), 404

    @app.route("/api/portfolio", methods=["GET", "POST"])
    def portfolio():
        nonlocal worker_loop, worker_thread
        wait_revision = request.args.get("after", type=int)
        if request.method == "GET" and wait_revision is not None:
            with lock:
                if catalog:
                    lock.wait_for(lambda: state["revision"] != wait_revision or
                                  (state["status"] != "loading" and not state["retryingPremiums"]),
                                  timeout=PORTFOLIO_WAIT)
                    return jsonify(**state, **catalog)
        if request.method == "POST":
            # A request from this dashboard includes the custom header, which
            # prevents other origins from triggering IBKR work via a form.
            if request.headers.get("X-Dashboard-Refresh") != "1":
                return jsonify(error="Missing dashboard refresh header"), 403
            payload = request.get_json(silent=True) if request.is_json else {}
            if not isinstance(payload, dict):
                return jsonify(error="Invalid ruleset selection."), 400
            action = payload.get("action", "refresh")
            if action not in ("select", "refresh", "reload"):
                return jsonify(error="Invalid portfolio action."), 400
            target_combo = payload.get("comboKey")
            if target_combo is not None and (not isinstance(target_combo, str) or not target_combo):
                return jsonify(error="Invalid combo selection."), 400
            other_combos = payload.get("otherComboKeys", [])
            if not isinstance(other_combos, list) or not all(isinstance(item, str) for item in other_combos):
                return jsonify(error="Invalid combo list."), 400
            selections = None
            if target_combo is None and "ruleset" not in payload:
                selections = payload.get("comboRulesets", {})
                if not isinstance(selections, dict) or any(not isinstance(key, str) for key in selections.values()):
                    return jsonify(error="Invalid combo ruleset selections."), 400
        with lock:
            if state["status"] != "loading" or not catalog:
                rulesets, default = available_rulesets(startup)
                catalog.update(demo=args.demo, marketDataType=args.market_data_type, deltaLevels=DELTA_LEVELS,
                               defaultRuleset=default,
                               rulesets=[{"key": key, "name": name, "file": path.name if key == "@startup" else key}
                                         for key, (path, name) in rulesets.items()])
            if request.method == "POST" and state["status"] != "loading":
                current = state["ruleset"]
                key = default if selections is not None else payload.get("ruleset", current if current in rulesets else default)
                if not isinstance(key, str) or key not in rulesets:
                    return jsonify(error="This ruleset is unavailable. Reload the page to update the list."), 400
                path, _ = rulesets[key]
                filename = path.name if key == "@startup" else key
                cache_key = (target_combo, key) if selections is None else (target_combo, key, True)
                now = time.monotonic()
                for cached_key, (expires_at, _) in list(snapshots.items()):
                    if now >= expires_at or cached_key[1] not in rulesets:
                        del snapshots[cached_key]
                if action == "select" and selections is None and cache_key in snapshots:
                    _, data = snapshots[cache_key]
                    update_state(**data, ruleset=key, comboKey=target_combo, cached=True)
                    LOGGER.debug("Reused cached snapshot for %s", filename)
                    return jsonify(**state, **catalog)
                snapshots.pop(cache_key, None)
                message = "Reviewing positions with their combo rulesets" if selections is not None else f"Reviewing positions with {filename}"
                update_state(status="loading", message=message, ruleset=key,
                             comboKey=target_combo,
                             positionsPreview=None, premiumWarnings=[], retryingPremiums=False, cached=False)
                if worker_loop is None:
                    worker_loop = asyncio.new_event_loop()
                    worker_thread = threading.Thread(target=run_worker, args=(worker_loop,),
                                                     name="portfolio-refresh", daemon=True)
                    worker_thread.start()
                worker_loop.call_soon_threadsafe(jobs.put_nowait, (key, path, filename, target_combo, rulesets,
                                                                 selections, set(other_combos)))
            elif request.method == "POST":
                LOGGER.debug("Refresh already running for %s", state["ruleset"])
            return jsonify(**state, **catalog)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_spot_check_arguments(parser, DATA_DIR / "short_strangle_rules.json")
    parser.add_argument("--web-port", type=int, default=8088)
    parser.add_argument("--account", help="Limit the portfolio to one IBKR account")
    parser.add_argument("--demo", action="store_true", help="Use sample positions without connecting to IBKR")
    parser.add_argument("--debug", action="store_true", help="Log IBKR refresh steps and timings")
    args = parser.parse_args()
    if args.debug:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        LOGGER.setLevel(logging.DEBUG)
    try:
        load_spot_check_rules(args, args.ruleset.expanduser().resolve())
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"could not load ruleset {args.ruleset}: {exc}")
    app = create_app(args)
    try:
        app.run(host="127.0.0.1", port=args.web_port, threaded=True)
    finally:
        app.extensions["stop_portfolio_worker"]()


if __name__ == "__main__":
    main()
