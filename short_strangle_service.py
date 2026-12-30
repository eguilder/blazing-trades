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
    app = Flask(__name__, static_folder=None)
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
        return Response(PAGE, mimetype="text/html")

    @app.get("/favicon.svg")
    def favicon():
        return Response(FAVICON, mimetype="image/svg+xml")

    @app.get("/backtest")
    def backtest_page():
        html = render_template("panopticon_backtest.html", backtest_integration=BACKTEST_INTEGRATION)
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


FAVICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 34 34">
  <rect x=".5" y=".5" width="33" height="33" rx="8.5" fill="#16283a" stroke="#375d7f"/>
  <path fill="#79baff" fill-rule="evenodd" d="M15 8h4l6 17H9zm2 4-3.3 10h6.6z"/>
</svg>"""


PANOPTICON_THEME = r"""
  :root {
    color-scheme: dark;
    --bg: #0c1119; --panel: #131b27; --inset: #0f1722; --line: #28374a;
    --text: #ebf0f9; --muted: #9cacc1; --dim: #8296b1;
    --blue: #79baff; --purple: #c5a6ff; --green: #31d6a0;
    --amber: #ffba68; --red: #ff7282;
    --mono: "Cascadia Mono", Consolas, monospace;
    font: 15px/1.45 "Segoe UI", Arial, sans-serif;
  }
"""

PANEL_OVERLAY_STYLE = r"""
  .panel-overlay {
    width: min(94vw, 1480px); height: 91vh; height: 91dvh;
    max-width: 94vw; max-height: 91vh; margin: auto; padding: 0;
    background: var(--bg); color: var(--text); border: 1px solid #52779c;
    border-radius: 12px; overflow: auto; box-shadow: 0 20px 70px #0009;
  }
  .panel-overlay::backdrop { background: rgb(3 8 16 / .78); }
  .overlay-header {
    position: sticky; top: 0; z-index: 5; display: flex; justify-content: space-between;
    align-items: center; gap: 12px; padding: 9px 14px; border-bottom: 1px solid var(--line);
    background: var(--panel);
  }
  .overlay-content { padding: clamp(8px, 2vw, 18px); }
"""

PANEL_OVERLAY_HTML = """
<dialog class="panel-overlay" id="panel-overlay" aria-labelledby="overlay-title">
  <header class="overlay-header">
    <strong id="overlay-title"></strong>
    <button type="button" id="restore-panel" autofocus>Restore</button>
  </header>
  <div class="overlay-content" id="overlay-content"></div>
</dialog>
"""

PANEL_OVERLAY_SCRIPT = r"""
function createPanelOverlay(onChange) {
  const dialog = document.getElementById("panel-overlay");
  const restoreButton = document.getElementById("restore-panel");
  let entry;
  function restore(restoreFocus = true) {
    if (!entry) return;
    const {anchor, panel, trigger} = entry;
    entry = undefined;
    anchor.replaceWith(panel);
    dialog.close();
    onChange(panel, false);
    if (restoreFocus && trigger.isConnected) trigger.focus();
  }
  restoreButton.addEventListener("click", () => restore());
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    restore();
  });
  return {
    open(panel, trigger, title) {
      restore(false);
      // Move the existing panel so the canvas, Plotly traces and event handlers stay attached.
      const anchor = document.createComment("panel location");
      panel.before(anchor);
      document.getElementById("overlay-content").append(panel);
      document.getElementById("overlay-title").textContent = title;
      entry = {anchor, panel, trigger};
      dialog.showModal();
      restoreButton.focus();
      onChange(panel, true);
    },
    restore,
  };
}
"""


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Panopticon</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>""" + PANOPTICON_THEME + PANEL_OVERLAY_STYLE + r"""
  * { box-sizing: border-box; }
  body { margin: 0; min-width: 290px; background: var(--bg); color: var(--text); }
  body > header { border-bottom: 1px solid var(--line); background: #101723; }
  .bar, main, .workspace-tabs { width: min(1540px, 100%); margin: auto; padding-inline: clamp(14px, 3vw, 46px); }
  .bar { min-height: 74px; display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .brand, .connection, .block-heading, .card-head, .strike-row, .card-tags { display: flex; align-items: center; gap: 12px; }
  .brand strong { font-size: 15px; letter-spacing: .12em; text-transform: uppercase; }
  .logo { width: 34px; height: 34px; display: grid; place-items: center; border: 1px solid #375d7f; border-radius: 9px; color: var(--blue); background: #16283a; font: bold 22px var(--mono); }
  .connection { flex-wrap: wrap; justify-content: flex-end; color: var(--muted); font-size: 13px; }
  #excess-liquidity strong { color: var(--text); }
  .workspace-tabs { display: flex; flex-wrap: wrap; gap: 7px; padding-block: 0 11px; }
  .workspace-tabs button { background: transparent; color: var(--muted); }
  .workspace-tabs button[aria-selected="true"] { background: #1b2a3c; color: var(--text); border-color: #52779c; }
  #backtest-frame { display: block; width: 100%; min-height: 560px; border: 0; background: var(--bg); }
  #backtest-workspace.chart-maximized {
    position: fixed; inset: 0; width: 100%; padding: 0; z-index: 20; background: var(--bg);
  }
  .chart-maximized #backtest-frame { height: 100% !important; min-height: 0; }
  html.backtest-overlay-open { overflow: hidden; }
  .feed { display: inline-flex; gap: 8px; align-items: center; }
  .feed::before { content: ""; width: 8px; height: 8px; background: var(--blue); border-radius: 50%; }
  .feed[data-status="ready"]::before { background: var(--green); }
  .feed[data-status="error"]::before { background: var(--red); }
  button, select {
    font: inherit; color: var(--text); background: #1b2a3c; border: 1px solid #3b5068;
    border-radius: 8px; padding: 8px 13px;
  }
  button { cursor: pointer; font-weight: 600; }
  button:disabled, select:disabled { opacity: .63; cursor: wait; }
  button:hover:not(:disabled), select:hover { border-color: var(--blue); }
  :focus-visible { outline: 2px solid var(--blue); outline-offset: 3px; }
  main { padding-block: 29px 42px; }
  h1, h2, h3, p { margin: 0; }
  h1 { font-size: clamp(29px, 3.2vw, 45px); letter-spacing: -.035em; line-height: 1.12; }
  h2 { font-size: 19px; }
  #review { display: grid; gap: 18px; }
  .strangle-block { min-width: 0; border: 1px solid var(--line); background: var(--inset); border-radius: 11px; padding: 12px; }
  .block-heading { justify-content: space-between; flex-wrap: wrap; margin-bottom: 10px; }
  .position-heading { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 10px 14px; min-width: 0; }
  .ticker-badge {
    display: inline-flex; justify-content: center; align-items: center; min-width: 82px;
    max-width: 100%; padding: 8px 12px; border: 1px solid #375d7f; border-radius: 9px;
    background: #16283a; color: var(--blue); overflow-wrap: anywhere;
    font: 800 clamp(19px, 2vw, 24px)/1.2 var(--mono); letter-spacing: .05em;
  }
  .block-heading h2 { font-size: 19px; }
  .block-heading h2 strong { font-family: var(--mono); }
  .block-heading p { color: var(--muted); font-size: 12px; margin-top: 3px; }
  .combo-header-actions { display: flex; align-items: end; gap: 8px; max-width: 100%; margin-inline-start: auto; }
  .combo-summary { display: none; }
  .strangle-block.combo-collapsed .block-heading { margin-bottom: 0; }
  .strangle-block.combo-collapsed .combo-summary { display: block; }
  .strangle-block.combo-collapsed :is(.combo-metadata, .ruleset-controls, .combo-content) { display: none; }
  .picker { display: grid; gap: 5px; max-width: 100%; }
  .picker select { max-width: min(360px, 100%); }
  .ruleset-controls { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; max-width: 100%; }
  .label { font-size: 11px; font-weight: 700; letter-spacing: .095em; text-transform: uppercase; color: var(--muted); }
  .card, .portfolio, .notice {
    border-radius: 11px; border: 1px solid var(--line); background: var(--panel);
  }
  .notice { padding: 12px 15px; margin-bottom: 15px; color: var(--muted); }
  .notice[role="status"] { color: #ffdc73; }
  .notice.warning { color: var(--amber); border-color: #715439; }
  .notice.error { border-color: #884655; color: #ffb4bc; }
  .panels { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 15px; align-items: stretch; }
  .card { min-width: 0; border-top-color: #476480; overflow: hidden; }
  .card.proposed { border-top-color: #458470; }
  .card[aria-busy="true"] { opacity: .5; filter: grayscale(1); }
  .card.is-collapsed { align-self: start; }
  .card-head { flex-wrap: wrap; }
  .card-head .card-tags { margin-inline-start: auto; flex-wrap: wrap; gap: 6px; }
  .panel-actions { display: flex; gap: 5px; }
  .panel-actions button { padding: 3px 8px; min-width: 32px; min-height: 29px; }
  .card-summary { padding: 9px 14px; font-size: 13px; color: var(--muted); }
  .panel-overlay .panel-actions { display: none; }
  .panel-overlay .dial { width: min(100%, 960px); margin-inline: auto; }
  .card-head { padding: 16px 18px; justify-content: space-between; flex-wrap: wrap; border-bottom: 1px solid var(--line); }
  .badge { display: inline-flex; align-items: center; font: 600 11px var(--mono); border: 1px solid var(--line); border-radius: 6px; color: var(--muted); background: var(--inset); padding: 4px 8px; }
  .badge.action { color: var(--green); border-color: #2d635b; }
  .badge.alert { color: var(--amber); border-color: #715439; }
  .badge.breach, .negative { color: var(--red); }
  .positive { color: var(--green); }
  .dial { position: relative; background: radial-gradient(ellipse at 50% 86%, #1b2939, transparent 64%), #101823; }
  canvas { width: 100%; height: auto; display: block; aspect-ratio: 2.12; }
  .dial-readout { pointer-events: none; position: relative; text-align: center; margin-top: -8.5%; padding: 0 8px 12px; display: flex; justify-content: center; gap: clamp(12px, 4vw, 42px); }
  .dial-readout div { display: grid; gap: 2px; }
  .dial-readout strong { font: 700 clamp(16px, 2.5vw, 32px)/1 var(--mono); }
  .strike-row { display: grid; grid-template-columns: 1fr 1fr; border-block: 1px solid var(--line); gap: 0; }
  .strike { padding: 10px 15px; display: flex; justify-content: space-between; gap: 8px; align-items: baseline; background: #101925; }
  .strike + .strike { border-left: 1px solid var(--line); }
  .strike b { font-family: var(--mono); color: var(--text); }
  .strike small { font: 11px var(--mono); color: var(--muted); }
  .strike small.negative { color: var(--red); }
  .put { color: var(--blue); }
  .call { color: var(--purple); }
  .card-body { padding: 14px 16px; }
  .details { min-width: 0; overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; text-align: right; white-space: nowrap; }
  th, td { padding: 8px 8px; border-bottom: 1px solid #233143; }
  th:first-child, td:first-child { text-align: left; }
  th { font-size: 11px; letter-spacing: .045em; color: var(--muted); font-weight: 650; }
  td { font: 12px var(--mono); }
  tbody tr:last-child td { border-bottom: 0; }
  table small { color: var(--muted); display: block; margin-top: 3px; font-size: 10px; }
  .metrics { display: flex; gap: 8px 18px; flex-wrap: wrap; border-top: 1px solid var(--line); margin-top: 7px; padding: 10px 2px 3px; }
  .metrics span { font-size: 12px; color: var(--muted); }
  .metrics b { font-family: var(--mono); color: var(--text); margin-inline-start: 4px; }
  details > summary { cursor: pointer; font-weight: 600; color: var(--muted); }
  .landmarks { margin-top: 12px; padding: 10px 11px; background: var(--inset); border: 1px solid #253347; border-radius: 7px; }
  .landmarks summary { font-size: 12px; }
  .landmarks .details { margin-top: 5px; }
  .action-copy { color: var(--muted); font-size: 13px; margin-top: 11px; padding-top: 11px; border-top: 1px solid var(--line); }
  .action-copy ul { padding-left: 18px; margin: 6px 0 0; }
  .action-copy li + li { margin-top: 4px; }
  .action-copy li.alert { color: var(--amber); }
  .action-copy p + p { margin-top: 5px; }
  .spread-warning { display: block; padding: 7px 10px; color: var(--amber); background: #30251c;
    border-left: 3px solid var(--amber); border-radius: 4px; }
  .empty { color: var(--muted); padding: 26px 18px; }
  .empty .action-copy { border-top: 0; padding-top: 0; }
  .hold-checks h3 { font-size: 16px; color: var(--text); margin: 0 0 8px; }
  .hold-checks .values { font: 600 13px var(--mono); color: var(--text); margin: 14px 0; }
  .rule-check { border-top: 1px solid var(--line); padding: 13px 0; display: grid;
    grid-template-columns: minmax(115px, 30%) 1fr; gap: 8px; }
  .rule-check b { color: var(--text); }
  .rule-check span { display: block; margin-bottom: 4px; }
  .rule-check .met { color: var(--green); }
  .rule-check .unmet { color: var(--amber); }
  .hold-hedges { margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--line); }
  .hold-hedges h3 { color: var(--text); font-size: 15px; margin: 0 0 6px; }
  .hedge-choice { padding: 11px 13px; margin-top: 10px; background: var(--inset);
    border: 1px solid var(--line); border-radius: 7px; line-height: 1.55; }
  .hedge-choice b { color: var(--blue); }
  .hedge-choice strong { color: var(--text); }
  .hedge-choice .wide { color: var(--amber); }
  .model-note { color: var(--dim); font-size: 12px; padding: 11px 1px; }
  .portfolio { margin-top: 16px; padding: 13px 15px; }
  .portfolio .details { margin-top: 10px; }
  [hidden] { display: none !important; }
  @media (max-width: 1080px) { .panels { grid-template-columns: 1fr; } }
  @media (max-width: 570px) {
    .bar { padding-block: 10px; }
    .brand strong { max-width: 88px; font-size: 12px; }
    .logo { flex-shrink: 0; }
    .connection { gap: 6px; }
    .connection button { font-size: 12px; }
    .card-head { padding: 13px 12px; }
    .card-body { padding-inline: 9px; }
    th, td { padding-inline: 6px; }
    .strike { padding-inline: 9px; }
  }
</style>
</head>
<body>
<header>
  <div class="bar">
    <div class="brand"><span class="logo" aria-hidden="true">Δ</span><strong>Panopticon</strong></div>
    <div class="connection" id="position-connection">
      <span id="excess-liquidity">Excess liquidity <strong>—</strong></span>
      <span class="feed" id="feed">IBKR</span>
      <button id="refresh" type="button">Refresh positions</button>
    </div>
  </div>
  <nav class="workspace-tabs" role="tablist" aria-label="Panopticon views">
    <button id="positions-tab" type="button" role="tab" aria-controls="positions-workspace" aria-selected="true">Positions</button>
    <button id="backtest-tab" type="button" role="tab" aria-controls="backtest-workspace" aria-selected="false" tabindex="-1">Backtest</button>
  </nav>
</header>
<main id="positions-workspace" role="tabpanel" aria-labelledby="positions-tab">
  <div class="notice" id="notice" role="status" aria-live="polite">Loading positions…</div>
  <div id="review"></div>
  <details class="portfolio" id="portfolio" hidden>
    <summary id="portfolio-title">IBKR positions</summary>
    <div class="details" id="portfolio-table"></div>
  </details>
</main>
<main id="backtest-workspace" role="tabpanel" aria-labelledby="backtest-tab" hidden>
  <iframe id="backtest-frame" title="Short strangle backtest and ruleset ratings"
          sandbox="allow-scripts allow-downloads" referrerpolicy="no-referrer"></iframe>
</main>
""" + PANEL_OVERLAY_HTML + r"""
<script>
"use strict";
""" + PANEL_OVERLAY_SCRIPT + r"""
const $ = id => document.getElementById(id);
const escape = value => String(value ?? "—").replace(/[&<>"']/g, char =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
const numeric = value => typeof value === "number" && Number.isFinite(value);
const num = (value, digits = 2) => numeric(value) ? value.toLocaleString(undefined,
  {minimumFractionDigits: digits, maximumFractionDigits: digits}) : "—";
const strikePrice = value => numeric(value) ? value.toLocaleString(undefined,
  {minimumFractionDigits: 2, maximumFractionDigits: 6}) : "—";
const signed = (value, digits = 3) => numeric(value) ? (value > 0 ? "+" : "") + num(value, digits) : "—";
const qty = value => numeric(value) ? value.toLocaleString(undefined, {maximumFractionDigits: 4}) : "—";
const percent = value => numeric(value) ? num(value * 100, 1) + "%" : "—";
const rightName = right => right === "P" ? "Put" : "Call";
const rightClass = right => right === "P" ? "put" : "call";
const marketTypes = {1: "Live", 2: "Frozen", 3: "Delayed", 4: "Delayed-frozen"};
const panelResults = new Map();
const comboSelections = new Map();
let excessLiquidity = [];
const collapsedPanels = new Set();
const collapsedCombos = new Set();
let snapshot, renderedAt, rosterResult, revision, pendingCombo, pendingSelection, loadingPortfolio = false;
let initialRefreshPending = true;
let levels = [], charts = [], rulesetCatalog = [], blocks = [];
let premiumWatch;
let maximizedPanel;
const positionOverlay = createPanelOverlay((panel, isOpen) => {
  setPanelCollapsed(panel, !isOpen && collapsedPanels.has(panel.dataset.panel));
  if (!isOpen) maximizedPanel = undefined;
  redraw();
});

function table(headers, rows, label) {
  return '<table aria-label="' + label + '"><thead><tr>' +
    headers.map(header => '<th scope="col">' + header + '</th>').join("") +
    '</tr></thead><tbody>' + rows.map(row => '<tr>' +
      row.map((field, index) => index ? '<td>' + field + '</td>' :
        '<th scope="row">' + field + '</th>').join("") + '</tr>').join("") +
    '</tbody></table>';
}

function showPortfolio({positions, reviews = [], warnings = [], unpaired = 0}, preview = false) {
  const order = new Intl.Collator("en", {numeric: true, sensitivity: "base"});
  const sortedPositions = [...positions].sort((a, b) =>
    order.compare(a.description, b.description) || order.compare(a.account, b.account));
  $("portfolio").hidden = false;
  $("portfolio").open = !reviews.length;
  $("portfolio-title").textContent = 'IBKR positions · ' + positions.length +
    (unpaired ? ' · ' + unpaired + ' unmatched short option legs' : '');
  $("portfolio-table").innerHTML = positions.length ? table(
    ["Instrument", "Type", "Strike", "Quantity", "Avg cost", "Currency", "Account"],
    sortedPositions.map(position => [escape(position.description), escape(position.type), strikePrice(position.strike), qty(position.quantity),
      num(position.averageCost), escape(position.currency), escape(position.account)]),
    "IBKR portfolio"
  ) : '<p class="empty">No open positions matched this view.</p>';
  if (warnings.length) {
    $("portfolio-table").insertAdjacentHTML("afterbegin", '<ul>' +
      warnings.map(warning => '<li>' + escape(warning) + '</li>').join("") + '</ul>');
  }
  if (preview) return;
  renderReview();
}

function expiries(group) {
  return [...new Set(group.current.legs.map(leg => leg.expiry))].join(" / ");
}

function dialLegs(position) {
  const [put, call] = position.legs;
  return position.callSpread ? [put, {...call, ...position.callSpread}] : position.legs;
}

function holdChecks(group) {
  const [put, call] = dialLegs(group.current);
  const values = Math.min(put.dte, call.dte) + ' DTE · Put |Δ| ' + num(Math.abs(put.delta), 3) +
    (group.current.callSpread ? ' · Net call |Δ| ' : ' · Call |Δ| ') + num(Math.abs(call.delta), 3);
  const rows = group.holdChecks.map(({rule, conditions}) =>
    '<div class="rule-check"><b>' + escape(rule) + '</b><div>' +
    conditions.map(({text, met}) => '<span class="' + (met ? 'met' : 'unmet') + '">' +
      (met ? '✓ Met' : '× Unmet') + ' · ' + escape(text) + '</span>').join('') + '</div></div>');
  return '<div class="hold-checks"><h3>Why HOLD?</h3>' +
    '<p>Each action requires all its conditions to be met.</p><p class="values">' + values + '</p>' +
    rows.join('') + '</div>';
}

function holdHedges({holdHedges, current, symbol, currency}) {
  const {shares, option, optionIssue} = holdHedges || {};
  if (!shares && !option && !optionIssue) return "";
  const after = value => 'Net Δ in shares ' + signed(current.netDelta, 1) + ' → ' +
    signed(Math.abs(value) < 0.05 ? 0 : value, 1);
  const choices = [];
  if (shares) {
    const count = Math.abs(shares.quantity);
    choices.push('<b>HEDGE · Shares</b><p><strong>' + (shares.quantity > 0 ? 'Buy ' : 'Short ') +
      qty(count) + ' ' + escape(symbol) + (count === 1 ? ' share' : ' shares') +
      '</strong></p>' + after(shares.after));
  }
  if (option) {
    const price = value => num(value, 3);
    const limit = option.bid < option.mid ?
      'Below-mid limit at the bid ' + price(option.bid) + ' · Debit ' + num(option.bidDebit) +
        ' ' + escape(currency) + ' if filled. A fill is not guaranteed.' : 'Bid and ask are equal.';
    choices.push('<b>HEDGE · Options</b><p><strong>Buy ' + qty(option.quantity) + ' × ' +
      escape(symbol) + ' ' + escape(option.expiry) + ' ' + strikePrice(option.strike) + ' ' +
      rightName(option.right).toLowerCase() + '</strong> · Δ ' + signed(option.delta) +
      (option.estimated ? ' (estimated)' : '') + '</p>' + after(option.after) +
      '<p>Bid ' + price(option.bid) + ' · Mid ' + price(option.mid) + ' · Ask ' + price(option.ask) +
      (option.wide ? ' · <span class="wide">Wide spread</span>' : '') + '</p><p>' + limit + '</p>');
  } else if (optionIssue) {
    choices.push('<b>HEDGE · Options</b><p>' + escape(optionIssue) + '</p>');
  }
  return '<section class="hold-hedges"><h3>Optional hedges</h3>' +
    (option && shares ? '<p>These are separate alternatives. Each starts from the current position.</p>' : '') +
    choices.map(choice => '<div class="hedge-choice">' + choice + '</div>').join('') + '</section>';
}

function tradeCopy(group) {
  const {account, tradeShares, replacementNeeded, cashFlow, currency, wideSpreads = [], issues, action, reasons,
    initMarginChange, marginPreviewIssue} = group;
  const messages = [];
  const showChecks = action === "HOLD" && group.holdChecks?.length;
  if (tradeShares || replacementNeeded) {
    const baseCurrency = excessLiquidity.find(row => row.account === account)?.currency;
    const margin = numeric(initMarginChange) ? signed(initMarginChange, 2) : "Unavailable";
    messages.push('<span title="IBKR initMarginChange">Initial margin change</span> <strong>' + margin +
      (numeric(initMarginChange) && baseCurrency ? ' ' + escape(baseCurrency) : '') + '</strong>' +
      (marginPreviewIssue ? ' · ' + escape(marginPreviewIssue) : ''));
  }
  if (tradeShares) {
    const side = tradeShares < 0 ? "Sell" : group.current.shares < 0 ? "Buy to cover" : "Buy";
    messages.push(side + ' ' + qty(Math.abs(tradeShares)) + ' ' + escape(group.symbol) + ' shares');
  }
  if (Object.keys(issues).length) {
    for (const [right, issue] of Object.entries(issues)) {
      messages.push(rightName(right) + ' replacement unavailable · ' + escape(issue));
    }
  } else if (replacementNeeded) {
    messages.push(numeric(cashFlow) ? 'Estimated option ' + (cashFlow >= 0 ? "credit" : "debit") +
      ' <strong>' + num(Math.abs(cashFlow)) + ' ' + escape(currency) + '</strong> at bid/ask mids' :
      'Option cash flow unavailable · bid/ask mids required for all changed legs');
    if (wideSpreads.length) {
      const legs = wideSpreads.map(({side, strike, right, spread}) =>
        escape(side) + ' ' + strikePrice(strike) + ' ' + rightName(right).toLowerCase() +
        ' (' + percent(spread) + ' of midpoint)');
      const impact = cashFlow > 0 ? 'The actual credit may be lower.' :
        cashFlow < 0 ? 'The actual debit may be higher.' : 'You may receive less or pay more than the midpoint estimate.';
      messages.push('<span class="spread-warning"><b>Wide bid/ask spread' + (legs.length > 1 ? 's' : '') +
        '</b> · ' + legs.join(' · ') + '. ' + impact + '</span>');
    }
  } else if (!tradeShares && !showChecks) {
    messages.push(action.includes("CLOSE_REVIEW") ? "Review the position before closing." :
      reasons.some(reason => reason.includes("delta unavailable")) ? "Option delta data is unavailable for this review." :
      action === "HOLD" ? "<strong>HOLD · Keep the current position. No trade is recommended.</strong>" :
      "No trade proposed for this snapshot.");
  }
  const holdDetails = action === "HOLD" ? (showChecks ? holdChecks(group) : "") + holdHedges(group) : "";
  return holdDetails + '<div class="action-copy">' + messages.map(message => '<p>' + message + '</p>').join("") +
    (reasons.length ? '<ul>' + reasons.map((reason, index) => {
      const alert = group.reasonAlerts?.[index];
      const style = alert == null ? '' : alert ? ' class="alert"' : ' class="positive"';
      return '<li' + style + '>' + escape(reason) + '</li>';
    }).join("") + '</ul>' : "") + '</div>';
}

function renderReview() {
  const openPanel = maximizedPanel;
  positionOverlay.restore(false);
  charts = [];
  blocks = (snapshot?.reviews || []).map(group => {
    const key = group.comboKey;
    return panelResults.get(key) || {key, group, ruleset: group.rulesetKey || rosterResult.ruleset, result: rosterResult};
  });
  if (!blocks.length) {
    $("review").innerHTML = '<div class="notice">No matched short put and call pairs available for review.</div>';
    return;
  }
  $("review").innerHTML = blocks.map(renderBlock).join("") +
    '<p class="model-note">The white needle shows combo Δ. The longer orange needle shows put Δ and the shorter one shows call Δ. Behind the delta dial, the shaded blue needle points to Spot on the price arc. The teal IV markers show an approximate one-standard-deviation move from spot. The proposed price arc spans two standard deviations when both legs have IV. The lower and upper bounds use the put’s and call’s respective IV and time to expiry. Θ, Γ and Vega are per-share option Greeks. * Locally estimated Greek.</p>';
  for (const block of $("review").querySelectorAll(".strangle-block")) {
    addComboCharts(block, blocks[Number(block.dataset.position)].group);
  }
  redraw();
  if (openPanel) {
    const panel = [...$("review").querySelectorAll("[data-panel]")]
      .find(element => element.dataset.panel === openPanel);
    if (panel) maximizePosition(panel);
  }
}

function addComboCharts(block, {current, proposed, spot}) {
  const positions = [current, proposed].filter(Boolean);
  const currentRange = dialRange(spot, positions);
  const deltaLimit = Math.max(0.5, ...positions.flatMap(position =>
    [position.comboDelta, ...dialLegs(position).map(leg => leg.delta)]).filter(numeric)
    .map(value => Math.ceil(Math.abs(value) * 2) / 2));
  for (const canvas of block.querySelectorAll("canvas")) {
    const isCurrent = canvas.dataset.dial === "current";
    const position = isCurrent ? current : proposed;
    const range = isCurrent ? currentRange : proposedDialRange(spot, position);
    charts.push({canvas, position, spot, range, deltaLimit});
  }
}

function updateCombo(index, block) {
  const previous = $("review").querySelector('.strangle-block[data-position="' + index + '"]');
  const oldKey = blocks[index].key;
  const suffix = [":current", ":proposed"].find(view => oldKey + view === maximizedPanel);
  const openPanel = suffix && block.key + suffix;
  if (openPanel) positionOverlay.restore(false);
  if (oldKey !== block.key) {
    panelResults.delete(oldKey);
    if (comboSelections.delete(oldKey)) comboSelections.set(block.key, block.ruleset);
    if (collapsedCombos.delete(oldKey)) collapsedCombos.add(block.key);
    for (const view of [":current", ":proposed"]) {
      if (collapsedPanels.delete(oldKey + view)) collapsedPanels.add(block.key + view);
    }
  }
  snapshot.reviews[index] = block.group;
  panelResults.set(block.key, block);
  charts = charts.filter(({canvas}) => !previous.contains(canvas));
  previous.insertAdjacentHTML("afterend", renderBlock(block, index));
  const replacement = previous.nextElementSibling;
  previous.remove();
  blocks[index] = block;
  const firstChart = charts.length;
  addComboCharts(replacement, block.group);
  for (const chart of charts.slice(firstChart)) drawDial(chart);
  if (openPanel) {
    const panel = [...replacement.querySelectorAll("[data-panel]")]
      .find(element => element.dataset.panel === openPanel);
    if (panel) maximizePosition(panel);
  }
}

function renderBlock({group, ruleset, result}, index) {
  const {symbol, currency, account, current, proposed, historicalVol, action} = group;
  const collapsed = collapsedCombos.has(group.comboKey);
  const contentId = "combo-content-" + index;
  const toggleLabel = collapsed ? "Expand combo" : "Collapse combo";
  const minDte = Math.min(...current.legs.map(leg => leg.dte));
  const [put, call] = current.legs;
  const summary = escape(expiries(group)) + ' · Put ' + strikePrice(put.strike) + ' / Call ' +
    strikePrice(call.strike) + ' · Combo Δ ' + signed(current.comboDelta) + ' · ' +
    escape(action.replaceAll("_", " "));
  const premium = numeric(current.comboPremium)
    ? current.comboPremium.toLocaleString(undefined, /^[A-Z]{3}$/.test(currency)
      ? {style: "currency", currency, minimumFractionDigits: 2, maximumFractionDigits: 2}
      : {minimumFractionDigits: 2, maximumFractionDigits: 2})
    : "Unavailable";
  const options = rulesetCatalog.map(item => '<option value="' + escape(item.key) + '"' +
    (item.key === ruleset ? ' selected' : '') + '>' + escape(item.name === item.file ? item.file :
      item.name + " · " + item.file) + '</option>').join("");
  const wings = (current.premiumWings || []).map(wing =>
    qty(wing.quantity) + ' ' + rightName(wing.right) + ' ' + strikePrice(wing.strike));
  const heading = '<header class="block-heading"><div class="position-heading"><span class="ticker-badge">' +
    escape(symbol) + '</span><div><h2 title="Net extrinsic premium at current quotes">Combo Premium <strong>' +
    escape(premium) + '</strong></h2><p class="combo-summary">' + summary +
    '</p><div class="combo-metadata"><p>' + escape(expiries(group)) + ' · ' + minDte +
    ' DTE · ' + escape(account) + ' · HV ' + percent(historicalVol) + '</p>' +
    (wings.length ? '<p>' + escape(current.strategy) + ' · Long ' + escape(wings.join(' · ')) + '</p>' : '') +
    (result ? '<p>' + (result.cached ? 'Cached snapshot ' : 'Snapshot ') +
      escape(new Date(result.updatedAt).toLocaleString()) + '</p>' : '') +
    '</div></div></div><div class="combo-header-actions"><div class="ruleset-controls"><label class="picker"><span class="label">Ruleset</span>' +
    '<select data-ruleset>' + options + '</select></label><button type="button" data-reload ' +
    'title="Reload this combo with fresh data">Reload</button></div><button type="button" data-combo-collapse ' +
    'aria-controls="' + contentId + '" aria-expanded="' + !collapsed + '" aria-label="' + toggleLabel +
    '" title="' + toggleLabel + '">' + (collapsed ? '+' : '−') + '</button></div></header>';
  return '<section class="strangle-block' + (collapsed ? ' combo-collapsed' : '') + '" data-position="' + index +
    '">' + heading + '<div class="notice warning" data-panel-error role="status" hidden></div>' +
    '<div class="combo-content" id="' + contentId + '"><div class="panels">' +
    card("Current position", group, current, false, index) + card("Proposed trade", group, proposed, true, index) +
    '</div>' + (current.shares && snapshot.reviews.filter(other => other.account === account &&
      other.symbol === symbol && other.currency === currency).length > 1 ?
      '<p class="model-note">This stock position is shared with other reviews for the same underlying and account. Share-equivalent deltas across these reviews overlap.</p>' : "") +
    '</div></section>';
}

function card(title, group, position, proposed, index) {
  const {symbol, spot, currency, action} = group;
  const view = proposed ? "proposed" : "current";
  const panelKey = group.comboKey + ":" + view;
  const contentId = "position-" + index + "-" + view;
  const collapsed = collapsedPanels.has(panelKey);
  const collapseLabel = collapsed ? "Expand" : "Minimize";
  const summary = position ? "Put " + strikePrice(position.legs[0].strike) + " / Call " +
    strikePrice(position.legs[1].strike) + " · Combo Δ " + signed(position.comboDelta) + " · Spot " + num(spot) +
    (!proposed && numeric(position.comboPremium) ? " · Premium " + num(position.comboPremium) + " " + currency : "") :
    action.replaceAll("_", " ") + " · " + (group.reasons[0] || "No proposed adjustment.");
  const copy = proposed ? tradeCopy(group) : "";
  const badgeAction = action === "HOLD" && (group.holdHedges?.shares || group.holdHedges?.option)
    ? "HEDGE" : action;
  const badge = proposed
    ? '<span class="badge ' + (badgeAction === "HOLD" ? "" : "alert") + '">' + escape(badgeAction.replaceAll("_", " ")) + '</span>'
    : '<span class="badge">AT SNAPSHOT</span>';
  const start = '<section class="card' + (proposed ? ' proposed' : '') + (collapsed ? ' is-collapsed' : '') +
    '" data-panel="' + escape(panelKey) + '" data-panel-title="' + escape(symbol + " · " + title) + '">' +
    '<div class="card-head"><h2>' + title + '</h2><div class="card-tags">' + badge +
    '<div class="panel-actions"><button type="button" data-collapse aria-controls="' + contentId +
    '" aria-expanded="' + !collapsed + '" title="' + collapseLabel + '" aria-label="' + collapseLabel +
    '">' + (collapsed ? '+' : '−') + '</button><button type="button" data-maximize aria-label="Maximize" ' +
    'title="Maximize">⤢</button></div></div></div>' +
    '<p class="card-summary"' + (collapsed ? '' : ' hidden') + '><strong>' + escape(symbol) +
    '</strong> · ' + escape(summary) + '</p>' +
    '<div class="position-panel-content" id="' + contentId + '"' + (collapsed ? ' hidden' : '') + '>';
  if (!position) return start + '<div class="empty">' + copy + '</div></div></section>';
  const [put, call] = dialLegs(position);
  const [ivLow, ivHigh] = position.ivMove || [];
  const thetaTotal = signed(position.thetaSum, 4);
  const dial = '<div class="dial"><canvas data-dial="' + view + '" role="img" aria-label="Combo delta ' +
    signed(position.comboDelta) + ', short put delta ' + signed(put.delta) +
    (position.callSpread ? ', net call delta ' : ', short call delta ') +
    signed(call.delta) + ', spot ' + num(spot) + ', put strike ' + strikePrice(put.strike) +
    ', call strike ' + strikePrice(call.strike) + ', IV move lower bound ' + num(ivLow) +
    ', upper bound ' + num(ivHigh) + '"></canvas><div class="dial-readout">' +
    '<div><span class="label">Combo Δ</span><strong>' + signed(position.comboDelta) + '</strong></div>' +
    '<div><span class="label">Spot · ' + escape(currency) + '</span><strong>' + num(spot) + '</strong></div>' +
    '<div><span class="label">Combo Θ/day</span><strong>' + thetaTotal + '</strong></div></div></div>';
  const strikes = '<div class="strike-row">' + dialLegs(position).map(leg =>
    '<div class="strike"><span class="' + rightClass(leg.right) + '">' + rightName(leg.right) +
    ' strike</span><b>' + strikePrice(leg.strike) + '</b><small' + (leg.breached ? ' class="negative" title="Short strike breached"' : '') +
    '>' + (leg.right === "C" && position.callSpread ? 'Net Δ ' : 'Δ ') +
    signed(leg.delta) + (leg.deltaEstimated ? '*' : '') + '</small>' +
    '</div>').join("") + '</div>';
  const rows = [...position.legs, ...(position.longLegs || [])].map(leg => [
      '<span class="' + rightClass(leg.right) + '">' + (leg.quantity > 0 ? 'Long ' : '') + rightName(leg.right) + '</span>' +
        (leg.change ? ' · ' + escape(leg.change) : '') + '<small>' + escape(leg.expiry) + '</small>',
      strikePrice(leg.strike), qty(leg.quantity), signed(leg.delta) + (leg.deltaEstimated ? '*' : ''),
      signed(leg.theta, 4) + (leg.thetaEstimated ? '*' : ''),
      num(leg.gamma, 4), num(leg.vega, 4),
      '<span title="' + escape(leg.ivSource || (numeric(leg.iv) ? "Sample IV" : "Contract IV unavailable")) + '">' +
      percent(leg.iv) + '</span>',
      '<span title="' + escape(leg.premiumSource) + '">' + num(leg.premium) + '</span>'
    ]);
  if (position.callSpread) {
    rows.push(['<strong class="call">Net call</strong>', '', '',
      signed(call.delta) + (call.deltaEstimated ? '*' : ''),
      signed(call.theta, 4) + (call.thetaEstimated ? '*' : ''),
      signed(call.gamma, 4), signed(call.vega, 4), '', '']);
  }
  const legs = table(["Leg / expiry", "Strike", "Qty", "Δ", "Θ/day", "Γ", "Vega", "IV", "Premium"],
    rows, "Leg Greeks");
  const landmarks = '<details class="landmarks"><summary>Estimated spot by |Δ|</summary><div class="details">' +
    table(["Short leg", "Strike", ...levels.map(level => level.toFixed(2))], position.legs.map(leg => [
      '<span class="' + rightClass(leg.right) + '">' + rightName(leg.right) + '</span>' +
        (!numeric(leg.iv) && leg.landmarks.length ? '<small>Historical vol</small>' : ''),
      strikePrice(leg.strike),
      ...levels.map(level => num(leg.landmarks.find(item => item.delta === level)?.spot))
    ]), "Estimated spot prices by absolute option delta") + '</div></details>';
  const metrics = '<div class="metrics"><span>Net Δ (shares) <b>' + signed(position.netDelta, 1) +
    '</b></span><span>Combo Δ <b>' + signed(position.comboDelta) +
    '</b></span><span>ΣΘ/day <b>' + thetaTotal +
    '</b></span><span>IV move (1σ) <b>' + num(ivLow) + ' – ' + num(ivHigh) +
    '</b></span><span>Premium move <b>' + (position.move ? position.move.map(value => num(value)).join(' – ') : '—') +
    '</b></span>' + (position.shares || group.current.shares ? '<span>Stock <b>' + qty(position.shares) + ' shares</b></span>' : '') + '</div>';
  return start + dial + strikes + '<div class="card-body"><div class="details">' + legs + '</div>' +
    metrics + landmarks + copy + '</div></div></section>';
}

function setPanelCollapsed(panel, collapsed) {
  const button = panel.querySelector("[data-collapse]");
  const label = collapsed ? "Expand" : "Minimize";
  panel.classList.toggle("is-collapsed", collapsed);
  panel.querySelector(".position-panel-content").hidden = collapsed;
  panel.querySelector(".card-summary").hidden = !collapsed;
  button.textContent = collapsed ? "+" : "−";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-expanded", String(!collapsed));
}

function maximizePosition(panel) {
  positionOverlay.open(panel, panel.querySelector("[data-maximize]"), panel.dataset.panelTitle);
  maximizedPanel = panel.dataset.panel;
}

function dialRange(spot, positions) {
  const prices = positions.flatMap(position => [
    ...position.legs.map(leg => leg.strike), ...(position.ivMove || [])
  ]).filter(numeric);
  if (numeric(spot) && spot > 0) prices.push(spot);
  const low = Math.min(...prices), high = Math.max(...prices);
  const pad = Math.max((high - low) * 0.15, high * 0.01);
  return [Math.max(0, low - pad), high + pad];
}

function proposedDialRange(spot, position) {
  const [low, high] = position.ivMoveTwoSigma || [];
  return numeric(low) && numeric(high) && low < high ? [low, high] : dialRange(spot, [position]);
}

function redraw() {
  for (const chart of charts) drawDial(chart);
}

function drawDial({canvas, position, spot, range, deltaLimit}) {
  const {width, height} = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);
  const compact = width < 440;
  const x = width / 2, y = height * 0.72;
  const radius = Math.max(12, Math.min(width * 0.35, y - (compact ? 44 : 48)));
  const [low, high] = range;
  const [put, call] = dialLegs(position);
  const angle = price => Math.PI + Math.PI * Math.max(0, Math.min(1, (price - low) / (high - low)));
  const xy = (a, r) => [x + Math.cos(a) * r, y + Math.sin(a) * r];
  const line = (a, inner, outer, color, weight) => {
    ctx.beginPath(); ctx.moveTo(...xy(a, inner)); ctx.lineTo(...xy(a, outer));
    ctx.strokeStyle = color; ctx.lineWidth = weight; ctx.stroke();
  };
  const arc = (start, end, r, color, weight) => {
    ctx.beginPath(); ctx.arc(x, y, r, start, end);
    ctx.strokeStyle = color; ctx.lineWidth = weight; ctx.stroke();
  };
  const colorAt = price => {
    if (price <= put.strike || price >= call.strike) return "#e85a6e";
    const weight = Math.abs((price - put.strike) * 2 / (call.strike - put.strike) - 1);
    const ends = [245, 163, 72], center = [38, 202, 145];
    return 'rgb(' + center.map((value, i) => Math.round(value + (ends[i] - value) * weight)).join(",") + ')';
  };
  const arcWidth = compact ? 12 : 17;
  arc(Math.PI, 2 * Math.PI, radius, "#26364b", arcWidth + 8);
  for (let i = 0; i < 180; i++) {
    arc(Math.PI * (1 + i / 180), Math.PI * (1 + Math.min(i + 1.45, 180) / 180), radius,
      colorAt(low + (i + 0.5) / 180 * (high - low)), arcWidth);
  }
  const fontSize = compact ? 8 : 11;
  ctx.font = '600 ' + fontSize + 'px Consolas, monospace';
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const deltaRadius = radius * 0.68;
  if (numeric(spot) && spot > 0) {
    const a = angle(spot);
    const start = xy(a, deltaRadius + 2);
    const tip = xy(a, radius - arcWidth / 2 + 1);
    const halfWidth = Math.max(3, radius * .035);
    const dx = Math.sin(a) * halfWidth;
    const dy = -Math.cos(a) * halfWidth;
    const shading = ctx.createLinearGradient(...start, ...tip);
    shading.addColorStop(0, "rgba(121, 186, 255, 0.12)");
    shading.addColorStop(1, "rgba(156, 219, 255, 0.9)");
    ctx.beginPath();
    ctx.moveTo(start[0] + dx, start[1] + dy);
    ctx.lineTo(...tip);
    ctx.lineTo(start[0] - dx, start[1] - dy);
    ctx.closePath();
    ctx.fillStyle = shading;
    ctx.fill();
  }
  const deltaAngle = delta => 1.5 * Math.PI + (delta / deltaLimit) * Math.PI / 2;
  arc(Math.PI, 2 * Math.PI, deltaRadius, "#486078", 1);
  const tickLimit = Math.round(deltaLimit * 20);
  const majorSpacing = Math.PI * deltaRadius / tickLimit;
  const labelWidth = ctx.measureText(signed(deltaLimit, 2)).width;
  const labelInterval = 2 * Math.max(1, Math.ceil((labelWidth + 2) / (2 * majorSpacing)));
  const stagger = majorSpacing * (labelInterval / 2) < labelWidth + 2;
  const deltaLabels = [];
  for (let tick = -tickLimit; tick <= tickLimit; tick++) {
    const delta = tick / 20;
    const a = deltaAngle(delta);
    const major = tick % 2 === 0;
    line(a, deltaRadius - (major ? 6 : 3), deltaRadius,
      major ? "#a4bbd1" : "#627a92", major ? 1.25 : 1);
    const endpoint = Math.abs(tick) === tickLimit;
    if (!endpoint && (tick % labelInterval !== 0 || tickLimit - Math.abs(tick) < labelInterval / 2)) continue;
    const innerLabel = stagger && Math.abs(tick / labelInterval) % 2 === 1;
    const [lx, ly] = xy(a, deltaRadius + (endpoint ? 0 : innerLabel ? -14 : 10));
    deltaLabels.push([delta === 0 ? "0.0" : signed(delta, 2), lx, ly + (endpoint ? 8 : 0)]);
  }
  if (numeric(position.comboDelta)) {
    const a = deltaAngle(position.comboDelta);
    ctx.beginPath();
    ctx.moveTo(...xy(a - Math.PI / 2, compact ? 4 : 6));
    ctx.lineTo(...xy(a, deltaRadius - 3));
    ctx.lineTo(...xy(a + Math.PI / 2, compact ? 4 : 6));
    ctx.closePath();
    ctx.fillStyle = "#edf5ff";
    ctx.fill();
  }
  for (const [leg, length, color] of [[put, 0.82, "#ffac55"], [call, 0.65, "#ff853b"]]) {
    if (!numeric(leg.delta)) continue;
    const a = deltaAngle(leg.delta);
    line(a, 4, deltaRadius * length, color, compact ? 1.5 : 2);
    ctx.beginPath();
    ctx.arc(...xy(a, deltaRadius * length), compact ? 2 : 3, 0, 2 * Math.PI);
    ctx.fillStyle = color;
    ctx.fill();
  }
  ctx.beginPath(); ctx.arc(x, y, 5, 0, 2 * Math.PI);
  ctx.fillStyle = "#162437"; ctx.fill(); ctx.strokeStyle = "#d5e6fb"; ctx.lineWidth = 2; ctx.stroke();
  ctx.fillStyle = "#b1c3d8";
  for (const label of deltaLabels) ctx.fillText(...label);
  ctx.font = '700 ' + (compact ? 10 : 12) + 'px Consolas, monospace';
  const outerLabels = [];
  function labelOuterTick(a, tickRadius, text, color) {
    const [tickX, tickY] = xy(a, tickRadius);
    const halfWidth = ctx.measureText(text).width / 2 + 4;
    const labelX = Math.max(halfWidth, Math.min(width - halfWidth, tickX));
    let labelY = tickY - 10;
    while (outerLabels.some(label => Math.abs(label.x - labelX) < label.halfWidth + halfWidth &&
                                     Math.abs(label.y - labelY) < 15)) {
      labelY -= 15;
    }
    if (labelY < 8) labelY = tickY + 13;
    outerLabels.push({x: labelX, y: labelY, halfWidth});
    ctx.fillStyle = "#101823";
    ctx.fillRect(labelX - halfWidth, labelY - 7, halfWidth * 2, 14);
    ctx.fillStyle = color;
    ctx.fillText(text, labelX, labelY);
  }
  for (const leg of position.legs) {
    const a = angle(leg.strike);
    const color = leg.right === "P" ? "#8cc5ff" : "#cbb1ff";
    const tickRadius = radius + arcWidth / 2 + 5;
    line(a, radius - arcWidth / 2 - 7, tickRadius, color, 2);
    const strike = strikePrice(leg.strike);
    const label = leg.strike < low ? "← " + strike : leg.strike > high ? strike + " →" : strike;
    labelOuterTick(a, tickRadius, label, color);
  }
  if (numeric(spot) && spot > 0) {
    const a = angle(spot);
    const tickRadius = radius + arcWidth / 2 + 7;
    const color = "#9cdbff";
    line(a, radius - arcWidth / 2 + 1, tickRadius, "#142033", 6);
    line(a, radius - arcWidth / 2 + 1, tickRadius, color, 2);
    labelOuterTick(a, tickRadius, "Spot", color);
  }
  for (const [index, bound] of (position.ivMove || []).entries()) {
    if (!numeric(bound)) continue;
    const a = angle(bound);
    const tickRadius = radius + arcWidth / 2 + 9;
    const color = "#75ebd5";
    line(a, radius - arcWidth / 2, tickRadius, "#142033", 5);
    line(a, radius - arcWidth / 2, tickRadius, color, 2);
    labelOuterTick(a, tickRadius, "IV " + percent(position.legs[index].iv), color);
  }
  ctx.fillStyle = "#9cacc1"; ctx.textBaseline = "top";
  const priceLabelOffset = radius + 22;
  ctx.fillText(num(low), x - priceLabelOffset, y + 9);
  ctx.fillText(num(high), x + priceLabelOffset, y + 9);
}

function setPortfolioBusy(busy) {
  $("refresh").disabled = busy;
  for (const control of $("review").querySelectorAll("[data-ruleset], [data-reload]")) control.disabled = busy;
  for (const block of $("review").querySelectorAll(".strangle-block")) {
    const isPending = busy && blocks[Number(block.dataset.position)].key === pendingCombo;
    block.querySelector("[data-reload]").textContent = isPending ? "Reloading…" : "Reload";
    if (isPending) block.querySelector("[data-panel-error]").hidden = true;
    for (const card of block.querySelectorAll(".card")) card.setAttribute("aria-busy", String(isPending));
  }
  $("overlay-content").querySelector(".card")?.setAttribute("aria-busy",
    String(Boolean(busy && pendingCombo && maximizedPanel?.startsWith(pendingCombo + ":"))));
}

async function load(action, ruleset, comboKey, waitForUpdate = false) {
  if (loadingPortfolio) return;
  premiumWatch?.abort();
  if (action) {
    pendingCombo = comboKey;
    pendingSelection = action === "select" ? ruleset : undefined;
  }
  loadingPortfolio = true;
  setPortfolioBusy(true);
  let next;
  try {
    const url = waitForUpdate ? "/api/portfolio?after=" + revision : "/api/portfolio";
    const response = await fetch(url, action ?
      {method: "POST", headers: {"X-Dashboard-Refresh": "1", "Content-Type": "application/json"},
       body: JSON.stringify(comboKey ? {ruleset, action, comboKey,
         otherComboKeys: blocks.map(block => block.key).filter(key => key !== comboKey)} :
         {action, comboRulesets: Object.fromEntries(comboSelections)})} : {});
    const state = await response.json();
    if (!response.ok) throw new Error(state.error || "Portfolio request failed.");
    rulesetCatalog = state.rulesets;
    const feed = $("feed");
    feed.textContent = state.demo ? "Demo data" : "IBKR · " + marketTypes[state.marketDataType];
    feed.dataset.status = state.status;
    excessLiquidity = state.excessLiquidity;
    const multiAccount = new Set(excessLiquidity.map(row => row.account)).size > 1;
    $("excess-liquidity").innerHTML = 'Excess liquidity ' + (excessLiquidity.map(row =>
      (multiAccount ? escape(row.account) + ' ' : '') + '<strong>' + num(row.value) + ' ' +
      escape(row.currency) + '</strong>').join(' · ') || '<strong>—</strong>');
    showPortfolioStatus(state);
    if (initialRefreshPending && state.status !== "loading") {
      next = () => {
        initialRefreshPending = false;
        load("reload");
      };
      return;
    }
    if (state.status === "ready" && state.snapshot) {
      levels = state.deltaLevels;
      const result = {ruleset: state.snapshotRulesetKey, updatedAt: state.updatedAt, cached: state.cached};
      const key = state.comboKey;
      if (key === null) {
        snapshot = state.snapshot;
        rosterResult = result;
        panelResults.clear();
        const rosterKeys = new Set(snapshot.reviews.map(group => group.comboKey));
        for (const [id, selected] of comboSelections) {
          if (!rosterKeys.has(id) || !rulesetCatalog.some(item => item.key === selected)) comboSelections.delete(id);
        }
        showPortfolio(snapshot);
      } else {
        const [group] = state.snapshot.reviews;
        // A premium retry can arrive after the panel has already adopted the new contracts.
        const index = blocks.findIndex(block => block.key === key || block.key === group?.comboKey);
        if (index >= 0 && group) {
          const block = {key: group.comboKey, group, ruleset: result.ruleset, result};
          if (key === pendingCombo && result.ruleset === pendingSelection) comboSelections.set(block.key, result.ruleset);
          updateCombo(index, block);
        } else if (index >= 0) {
          showPanelError(key, state.snapshot.warnings.join(" ") || "No current review was returned for this pair.");
        }
      }
      renderedAt = state.updatedAt;
    } else if (!snapshot && state.positionsPreview && revision !== state.revision) {
      showPortfolio({positions: state.positionsPreview}, true);
    }
    revision = state.revision;
    if (state.status === "idle") {
      next = () => load("reload");
    } else if (state.status === "loading") {
      next = () => load(undefined, undefined, undefined, true);
    } else {
      if (state.status === "error") showPanelError(pendingCombo, state.message);
      if (state.retryingPremiums && !$("positions-workspace").hidden) watchPremiums();
    }
  } catch (error) {
    $("notice").hidden = false;
    $("notice").classList.remove("warning");
    $("notice").classList.add("error");
    $("notice").textContent = error.message || "Could not reach the portfolio service. Refresh to retry.";
    showPanelError(pendingCombo, $("notice").textContent);
  } finally {
    if (!next) pendingCombo = pendingSelection = undefined;
    loadingPortfolio = false;
    setPortfolioBusy(Boolean(next));
    if (next && !$("positions-workspace").hidden) next();
  }
}

function showPanelError(key, message) {
  const index = blocks.findIndex(block => block.key === key);
  if (index < 0) return;
  const panel = $("review").querySelector('.strangle-block[data-position="' + index + '"]');
  panel.querySelector("[data-ruleset]").value = blocks[index].ruleset;
  const error = panel.querySelector("[data-panel-error]");
  error.textContent = message + " Showing the previous snapshot.";
  error.hidden = false;
}

function showPortfolioStatus(state) {
  const notice = $("notice");
  const warnings = state.premiumWarnings || [];
  notice.hidden = state.status === "ready" && !warnings.length;
  notice.classList.toggle("error", state.status === "error");
  notice.classList.toggle("warning", warnings.length > 0);
  notice.textContent = [state.message, ...warnings,
    state.retryingPremiums ? "Retrying quotes in the background." :
    state.status === "error" && state.snapshot ? "Showing the last snapshot." : ""
  ].filter(Boolean).join(" ");
}

async function watchPremiums() {
  const watcher = new AbortController();
  premiumWatch = watcher;
  try {
    while (!watcher.signal.aborted && !$("positions-workspace").hidden) {
      const response = await fetch("/api/portfolio?after=" + revision, {signal: watcher.signal});
      if (!response.ok) break;
      const state = await response.json();
      if (watcher.signal.aborted) return;
      if (state.status !== "ready" || state.updatedAt !== renderedAt) {
        await load();
        return;
      }
      revision = state.revision;
      showPortfolioStatus(state);
      if (!state.retryingPremiums) return;
    }
  } catch (error) {
    if (!watcher.signal.aborted) console.warn("Could not check the premium retry", error);
  } finally {
    if (premiumWatch === watcher) premiumWatch = undefined;
  }
}

$("refresh").addEventListener("click", () => load("refresh"));
$("review").addEventListener("change", event => {
  if (!event.target.matches("[data-ruleset]")) return;
  const block = blocks[Number(event.target.closest(".strangle-block").dataset.position)];
  load("select", event.target.value, block.key);
});
$("review").addEventListener("click", event => {
  const comboControl = event.target.closest("[data-combo-collapse]");
  if (comboControl) {
    const block = comboControl.closest(".strangle-block");
    const {key} = blocks[Number(block.dataset.position)];
    const collapsed = block.classList.toggle("combo-collapsed");
    if (collapsed) collapsedCombos.add(key);
    else collapsedCombos.delete(key);
    const label = collapsed ? "Expand combo" : "Collapse combo";
    comboControl.textContent = collapsed ? "+" : "−";
    comboControl.title = label;
    comboControl.setAttribute("aria-label", label);
    comboControl.setAttribute("aria-expanded", String(!collapsed));
    if (!collapsed) redraw();
    return;
  }
  const panelControl = event.target.closest("[data-collapse], [data-maximize]");
  if (panelControl) {
    const panel = panelControl.closest("[data-panel]");
    if (panelControl.hasAttribute("data-maximize")) {
      maximizePosition(panel);
    } else {
      const key = panel.dataset.panel;
      const collapse = !collapsedPanels.has(key);
      if (collapse) collapsedPanels.add(key);
      else collapsedPanels.delete(key);
      setPanelCollapsed(panel, collapse);
      redraw();
    }
    return;
  }
  if (!event.target.matches("[data-reload]")) return;
  const block = blocks[Number(event.target.closest(".strangle-block").dataset.position)];
  load("reload", block.ruleset, block.key);
});
window.addEventListener("resize", redraw);

const workspaceViews = ["positions", "backtest"];
let portfolioStarted = false;
function setBacktestOverlay(open) {
  $("backtest-workspace").classList.toggle("chart-maximized", open);
  document.documentElement.classList.toggle("backtest-overlay-open", open);
  document.querySelector("body > header").inert = open;
}

function showWorkspace(view) {
  $("position-connection").hidden = view === "backtest";
  for (const candidate of workspaceViews) {
    const active = candidate === view;
    $(candidate + "-tab").setAttribute("aria-selected", String(active));
    $(candidate + "-tab").tabIndex = active ? 0 : -1;
    $(candidate + "-workspace").hidden = !active;
  }
  if (view === "backtest" && !$("backtest-frame").hasAttribute("src")) {
    $("backtest-frame").src = "/backtest";
  }
  if (view === "backtest") premiumWatch?.abort();
  if (view === "positions") {
    if ($("backtest-workspace").classList.contains("chart-maximized")) {
      $("backtest-frame").contentWindow.postMessage({type: "backtest-restore"}, "*");
      setBacktestOverlay(false);
    }
    if (!portfolioStarted || $("refresh").disabled || $("notice").classList.contains("warning")) {
      portfolioStarted = true;
      load();
    } else {
      redraw();
    }
  }
}
for (const view of workspaceViews) {
  const tab = $(view + "-tab");
  tab.addEventListener("click", () => { location.hash = view; });
  tab.addEventListener("keydown", event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === "Home" ? "positions" : event.key === "End" ? "backtest" :
      workspaceViews.find(candidate => candidate !== view);
    location.hash = next;
    $(next + "-tab").focus();
  });
}
function showHashWorkspace() {
  showWorkspace(location.hash === "#backtest" ? "backtest" : "positions");
}
window.addEventListener("hashchange", showHashWorkspace);
showHashWorkspace();

// Keep the chart iframe isolated from the portfolio API and pass only its data files.
window.addEventListener("message", async event => {
  const frame = $("backtest-frame");
  if (event.source !== frame.contentWindow || event.origin !== "null") return;
  const message = event.data;
  if (message?.type === "backtest-overlay" && typeof message.open === "boolean") {
    setBacktestOverlay(message.open && !$("backtest-workspace").hidden);
    return;
  }
  if (message?.type === "backtest-height" && Number.isFinite(message.height) && message.height > 0) {
    frame.style.height = (Math.ceil(message.height) + 4) + "px";
    return;
  }
  if (message?.type !== "backtest-data" || !["catalog", "rules", "history"].includes(message.kind)
      || !Number.isInteger(message.id) || typeof message.key !== "string") return;
  const reply = {type: "backtest-data-result", id: message.id};
  try {
    const response = await fetch("/api/backtest/" + message.kind + "?" + new URLSearchParams({key: message.key}));
    if (!response.ok) throw new Error((await response.json()).error);
    reply.value = message.kind === "history" ? await response.text() : await response.json();
  } catch (error) {
    reply.error = error.message || "Could not load backtest data.";
  }
  event.source.postMessage(reply, "*");
});
</script>
</body>
</html>"""


BACKTEST_INTEGRATION = r"""
<style>""" + PANOPTICON_THEME + PANEL_OVERLAY_STYLE + r"""
  :root, body { color: var(--text); background: var(--bg); }
  body { max-width: none; padding: 4px 2px 16px; }
  h1 { font-size: clamp(24px, 3vw, 36px); letter-spacing: -.035em; line-height: 1.12; }
  h2 { font-size: 19px; }
  p, .muted { color: var(--muted); }
  .bar, .panel {
    background: var(--panel); border: 1px solid var(--line); border-top-color: #476480;
    border-radius: 11px; padding: clamp(10px, 1.5vw, 16px);
  }
  input, button, .service-source select {
    font: inherit; color: var(--text); background: #1b2a3c; border: 1px solid #3b5068;
    border-radius: 8px; padding: 8px 13px;
  }
  input { background: var(--inset); min-width: 0; max-width: 100%; }
  input::placeholder { color: var(--dim); }
  input::file-selector-button { font: inherit; color: var(--text); background: #1b2a3c; border: 1px solid #3b5068; border-radius: 5px; margin-right: 8px; }
  button { font-weight: 600; }
  button:hover:not(:disabled), .service-source select:hover { border-color: var(--blue); }
  :focus-visible, .rule-info:focus { outline: 2px solid var(--blue); outline-offset: 3px; }
  .field, .stat span, details > summary { color: var(--muted); }
  details > summary { cursor: pointer; font-weight: 600; }
  .stat strong, td { font-family: var(--mono); }
  .tabs { border-color: var(--line); padding-block: 4px; }
  .tab, .chart-tools button { color: var(--muted); background: var(--inset); border: 1px solid var(--line); border-radius: 8px; }
  .tab.active, .chart-tools button:hover, .chart-tools button.active {
    color: var(--text); background: #1b2a3c; border-color: #52779c;
  }
  #trades-chart, #price-chart { height: clamp(440px, 65vh, 560px); }
  #price-chart { margin-top: 0; }
  .backtest-chart + .backtest-chart { margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--line); }
  .chart-toolbar { display: flex; gap: 8px; align-items: center; justify-content: flex-end; flex-wrap: wrap; }
  .chart-toolbar .chart-tools { margin: 0 auto 0 0; }
  .panel-overlay[open] { display: flex; flex-direction: column; }
  html.chart-dialog-open { overflow: hidden; }
  .panel-overlay .overlay-content { min-height: 0; flex: 1; display: flex; }
  .panel-overlay .backtest-chart { width: 100%; min-width: 0; display: flex; flex-direction: column; }
  .panel-overlay .backtest-chart [data-maximize-chart] { display: none; }
  .panel-overlay #trades-chart, .panel-overlay #price-chart { height: 100%; min-height: 0; flex: 1; }
  .chart-tools { flex-wrap: wrap; }
  .rule-group { color: var(--text); background: var(--inset); border-color: var(--line); }
  .rule-field small, .rule-info { color: var(--muted); }
  .rule-info { border-color: #3b5068; }
  th, td { border-color: #233143; }
  th { background: #1b2a3c; color: var(--muted); }
  #status { color: #ffdc73; }
  .error, #status.error { color: #ffb4bc; }
  .js-plotly-plot .plotly .modebar-btn path { fill: #9cacc1; }
  .js-plotly-plot .plotly .modebar-btn.active path,
  .js-plotly-plot .plotly .modebar-btn:hover path { fill: #79baff; }
  .js-plotly-plot .plotly .rangeslider-grabber-min,
  .js-plotly-plot .plotly .rangeslider-grabber-max { fill: #9cacc1; }
  .service-source { margin-bottom: 0; }
  .service-source select { max-width: min(100%, 340px); }
  .service-source .field { min-width: 0; max-width: 100%; }
  .service-source .rules-file-field { width: min(340px, 100%); }
  #service-ticker { width: 10ch; }
  #fill-cost { width: 9ch; }
  #ratings h2 { margin: 0; }
  #ratings p { margin: 6px 0 12px; }
  #ratings .table-wrap { max-height: 45vh; }
  #ratings th:nth-child(2), #ratings td:nth-child(2) { text-align: left; }
  #selected-rating { margin-bottom: 12px; }
  [hidden] { display: none !important; }
  #rate-all:disabled, #run:disabled { opacity: .65; cursor: wait; }
  #comparison-body .unrated { text-align: left; }
  @media (max-width: 560px) {
    .controls > .field { max-width: 100%; }
    .rule-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); }
  }
</style>
<template id="service-controls">
  <section class="bar controls service-source" aria-label="Backtest data">
    <label class="field">Ticker data CSV<select id="service-history">
      <option value="">Select a CSV from data/</option>
      <option value="@local" hidden disabled></option>
      <option value="@browse">Choose a local CSV…</option>
    </select></label>
    <label class="field">Ticker<input id="service-ticker" type="text" placeholder="e.g. MPWR" autocomplete="off"></label>
    <label class="field rules-file-field">Ruleset JSON<select id="service-rules">
      <option value="">Select a ruleset from data/</option>
      <option value="@local" hidden disabled></option>
      <option value="@browse">Choose a local JSON…</option>
    </select></label>
    <label class="field">Cost per fill<input id="fill-cost" type="number" value="100" min="0" step="any"></label>
    <button id="rate-all" type="button" disabled>Rate all data rulesets</button>
  </section>
</template>
<template id="service-ratings">
  <section class="bar" id="selected-rating" aria-label="Selected ruleset rating" hidden></section>
  <section class="bar" id="ratings" aria-labelledby="ratings-heading" hidden>
    <h2 id="ratings-heading">Ruleset ratings</h2>
    <p id="ratings-period"></p>
    <p class="muted">Score = gross P&amp;L − estimated fill costs − maximum daily-close drawdown. Higher scores rank first. Each trade row counts as one fill.</p>
    <div class="table-wrap">
      <table aria-label="Backtest ruleset ratings">
        <thead><tr><th>Rank</th><th>Ruleset</th><th>Score</th><th>Gross P&amp;L</th><th>Fill costs</th><th>Net P&amp;L</th><th>Max drawdown</th><th>Fills</th></tr></thead>
        <tbody id="comparison-body"></tbody>
      </table>
    </div>
  </section>
</template>
""" + PANEL_OVERLAY_HTML + r"""
<script>""" + PANEL_OVERLAY_SCRIPT + r"""
(() => {
  const controls = document.querySelector(".controls");
  controls.before($("service-controls").content.cloneNode(true));
  controls.after($("service-ratings").content.cloneNode(true));
  $("file").closest("label").hidden = true;
  $("load-rules").hidden = true;
  const resultViews = [document.querySelector("nav.tabs"), $("chart-view"), $("table-view")];
  for (const view of resultViews) view.hidden = true;
  $("status").setAttribute("role", "status");
  $("status").setAttribute("aria-live", "polite");
  const historySelect = $("service-history"), rulesSelect = $("service-rules"), tickerInput = $("service-ticker");
  let historyKey = "", rulesKey = "";
  const dashboardOrigin = new URL(location.href).origin;
  const chartOverlay = createPanelOverlay((panel, open) => {
    document.documentElement.classList.toggle("chart-dialog-open", open);
    if (window.parent !== window) {
      window.parent.postMessage({type: "backtest-overlay", open}, dashboardOrigin);
    }
    const graph = panel.querySelector(".js-plotly-plot");
    if (graph && typeof Plotly !== "undefined") {
      requestAnimationFrame(() => requestAnimationFrame(() => {
        if (graph.clientWidth && graph.clientHeight) Plotly.Plots.resize(graph);
      }));
    }
  });
  for (const [id, title] of [["trades-chart", "Estimated total P&L and trades"],
                            ["price-chart", "Underlying OHLC and open short strikes"]]) {
    const graph = $(id);
    const panel = document.createElement("section");
    panel.className = "backtest-chart";
    panel.setAttribute("aria-label", title);
    const toolbar = document.createElement("div");
    toolbar.className = "chart-toolbar";
    const maximize = document.createElement("button");
    maximize.type = "button";
    maximize.dataset.maximizeChart = "";
    maximize.textContent = "Maximize";
    maximize.setAttribute("aria-label", "Maximize " + title);
    maximize.addEventListener("click", () => chartOverlay.open(panel, maximize, title));
    graph.before(panel);
    if (id === "price-chart") toolbar.append($("price-timeframe-controls"));
    toolbar.append(maximize);
    panel.append(toolbar, graph);
  }
  let catalog = {histories: [], rulesets: []}, loading = false;
  const requests = new Map();
  let requestID = 0;

  function getData(kind, key = "") {
    const id = ++requestID;
    return new Promise((resolve, reject) => {
      requests.set(id, {resolve, reject});
      window.parent.postMessage({type: "backtest-data", id, kind, key}, dashboardOrigin);
    });
  }
  window.addEventListener("message", event => {
    if (event.source !== window.parent || event.origin !== dashboardOrigin) return;
    if (event.data?.type === "backtest-restore") {
      chartOverlay.restore(false);
      return;
    }
    if (event.data?.type !== "backtest-data-result") return;
    const {id, value, error} = event.data;
    const pending = requests.get(id);
    if (!pending) return;
    requests.delete(id);
    if (error) pending.reject(new Error(error));
    else pending.resolve(value);
  });

  function setBusy(busy) {
    loading = busy;
    for (const id of ["service-rules", "service-history", "service-ticker", "file",
                      "load-rules", "run", "fill-cost", "step", "rate"]) $(id).disabled = busy;
    $("rate-all").disabled = busy || !catalog.rulesets.length;
  }

  function status(message, error = false) {
    $("status").textContent = message;
    $("status").classList.toggle("error", error);
  }

  function renderThemedBacktest(result) {
    const theme = getComputedStyle(document.documentElement);
    const color = name => theme.getPropertyValue("--" + name).trim();
    const chartColors = {
      "#175cd3": color("blue"), "#2e90fa": color("blue"), "#7a5af8": color("purple"),
      "#12a150": color("green"), "#d92d20": color("red"), "#101828": color("red"),
      "#f79009": color("amber"), "#fdb022": "#ffdc73", "#c5cbd2": color("muted"),
    };
    const paintLine = line => ({...line, color: chartColors[line.color] || line.color});
    function styleTrace(trace) {
      const styled = {...trace};
      if (trace.line) styled.line = paintLine(trace.line);
      if (trace.marker) styled.marker = {...trace.marker,
        color: chartColors[trace.marker.color] || trace.marker.color,
        line: {...trace.marker.line, color: color("inset")},
      };
      for (const direction of ["increasing", "decreasing"]) {
        if (trace[direction]?.line) styled[direction] = {...trace[direction], line: paintLine(trace[direction].line)};
      }
      return styled;
    }
    function styleAxis(axis) {
      const styled = {...axis, color: color("muted"), gridcolor: color("line"),
        linecolor: color("line"), zerolinecolor: color("dim")};
      if (axis.rangeslider) styled.rangeslider = {...axis.rangeslider,
        bgcolor: color("inset"), bordercolor: color("line")};
      return styled;
    }
    const newPlot = Plotly.newPlot;
    Plotly.newPlot = (target, traces, layout, config) => newPlot.call(Plotly,
      target, traces.map(styleTrace), {
        ...layout,
        paper_bgcolor: color("panel"), plot_bgcolor: color("inset"),
        font: {family: '"Segoe UI", Arial, sans-serif', color: color("text")},
        xaxis: styleAxis(layout.xaxis), yaxis: styleAxis(layout.yaxis),
        hoverlabel: {bgcolor: color("panel"), bordercolor: color("line"), font: {color: color("text")}},
      }, config);
    try {
      render(result);
    } finally {
      Plotly.newPlot = newPlot;
    }
  }

  function guessTicker(filename) {
    const file = filename.split("/").at(-1).replace(/\.csv$/i, "");
    tickerInput.value = file.replace(/[_-](?:\d+[dmw]|daily)(?:[_-].*)?$/i, "").toUpperCase();
  }

  historySelect.addEventListener("change", () => {
    if (historySelect.value === "@browse") {
      historySelect.value = historyKey;
      $("file").click();
      return;
    }
    historyKey = historySelect.value;
    $("file").value = "";
    historySelect.querySelector('option[value="@local"]').hidden = true;
    if (historyKey) guessTicker(historyKey);
  });

  function showLocalFile(select, file) {
    const option = select.querySelector('option[value="@local"]');
    option.textContent = file.name;
    option.hidden = false;
    select.value = "@local";
  }

  $("file").addEventListener("change", () => {
    const file = $("file").files[0];
    if (!file) return;
    historyKey = "@local";
    showLocalFile(historySelect, file);
    guessTicker(file.name);
  });

  async function loadRules(key) {
    applyRuleset(await getData("rules", key));
    $("rules-summary").open = false;
  }
  rulesSelect.addEventListener("change", async () => {
    if (loading) return;
    if (rulesSelect.value === "@browse") {
      rulesSelect.value = rulesKey;
      $("rules-file").click();
      return;
    }
    if (!rulesSelect.value) {
      rulesSelect.value = rulesKey;
      return;
    }
    rulesKey = rulesSelect.value;
    $("rules-file").value = "";
    rulesSelect.querySelector('option[value="@local"]').hidden = true;
    setBusy(true);
    try {
      await loadRules(rulesKey);
      status("Ruleset loaded. Run the backtest to update the results.");
    } catch (error) {
      RULESET = null;
      $("rules-status").textContent = "Ruleset not loaded";
      $("rules-summary").hidden = true;
      status(error.message, true);
    } finally {
      setBusy(false);
    }
  });
  const loadUploadedRules = $("rules-file").onchange;
  $("rules-file").onchange = async () => {
    const file = $("rules-file").files[0];
    if (!file) return;
    rulesKey = "@local";
    showLocalFile(rulesSelect, file);
    setBusy(true);
    try {
      await loadUploadedRules();
      if (RULESET) status("Ruleset loaded. Run the backtest to update the results.");
    } finally {
      setBusy(false);
    }
  };

  async function selectedHistory() {
    const file = $("file").files[0];
    const filename = historyKey === "@local" ? file?.name : historyKey;
    if (!filename) throw new Error("Select a daily OHLC file under Ticker data CSV.");
    if (!tickerInput.value.trim()) guessTicker(filename);
    const ticker = tickerInput.value.trim().toUpperCase();
    const step = $("step").valueAsNumber, rate = $("rate").valueAsNumber, cost = $("fill-cost").valueAsNumber;
    if (!Number.isFinite(step) || step <= 0) throw new Error("Enter a positive strike increment.");
    if (!Number.isFinite(rate)) throw new Error("Enter a valid risk-free rate.");
    if (!Number.isFinite(cost) || cost < 0) throw new Error("Enter a nonnegative cost per fill.");
    const text = historyKey === "@local" ? await file.text() : await getData("history", historyKey);
    const bars = parseCsv(text.replace(/^\uFEFF/, ""));
    if (bars.length < 2 || bars.some(bar => {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(bar.day)) return true;
      const date = new Date(bar.day + "T00:00:00Z");
      return !Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== bar.day ||
        ![bar.open, bar.high, bar.low, bar.close].every(value => Number.isFinite(value) && value > 0);
    })) throw new Error("The CSV must contain dated daily open, high, low, and close prices.");
    if (bars.some((bar, index) => index > 0 && bar.day === bars[index - 1].day)) {
      throw new Error("This history contains multiple bars per date. Choose a daily CSV.");
    }
    return {bars, ticker, filename, step, rate, cost};
  }

  function runWithRules(input, ruleset) {
    validateRuleset(ruleset);
    const parameters = ruleset.parameters;
    if (input.bars.length < Math.max(parameters.vol_window, parameters.vol_baseline_window) + 2) {
      throw new Error("Not enough daily bars for this ruleset’s volatility windows.");
    }
    const previous = RULESET;
    try {
      RULESET = ruleset;
      return backtest(input.bars, input.step, input.rate);
    } finally {
      RULESET = previous;
    }
  }

  function rateResult(result, parameters, rate, cost) {
    if (!result.trades.length) throw new Error("No simulated trades for this history.");
    const open = new Map();
    let index = 0, cash = 0, shares = 0, peak = 0, drawdown = 0;
    for (const [barIndex, bar] of result.bars.entries()) {
      while (result.trades[index]?.day === bar.day) {
        const trade = result.trades[index++];
        cash += trade.cashFlow;
        if (trade.action === "HEDGE") shares = trade.shares;
        else if (trade.action === "HEDGE_EXIT") shares = 0;
        else if (trade.action === "ENTRY" || trade.note.startsWith("open ")) open.set(trade.leg, trade);
        else open.delete(trade.leg);
      }
      const vol = rv(result.bars.slice(Math.max(0, barIndex - parameters.vol_window), barIndex + 1),
                     parameters.vol_window) || .30;
      let grossMark = cash + shares * bar.close;
      for (const trade of open.values()) {
        const price = bs(bar.close, trade.strike, dte(bar.day, trade.expiry), vol, rate, trade.leg)[0];
        grossMark -= price * parameters.contract_multiplier;
      }
      peak = Math.max(peak, grossMark);
      drawdown = Math.max(drawdown, peak - grossMark);
    }
    const fills = result.trades.length, costs = fills * cost, net = result.pnl - costs;
    const score = net - drawdown;
    if (!Number.isFinite(score)) throw new Error("These inputs produced a non-finite score.");
    return {gross: result.pnl, fills, costs, net, drawdown, score};
  }

  const money = value => value.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});

  function showSelectedRating(input, label, rating) {
    const heading = document.createElement("strong");
    heading.textContent = input.ticker + " · " + label;
    const result = document.createElement("p");
    result.textContent = rating.error || "Score " + money(rating.score) + " · Net P&L " + money(rating.net) +
      " · Max drawdown " + money(rating.drawdown) + " · " + rating.fills + " fills";
    const panel = $("selected-rating");
    panel.replaceChildren(heading, result);
    panel.hidden = false;
  }

  function ratesTable(input, results) {
    const sorted = results.slice().sort((a, b) => {
      if (a.error || b.error) return Number(Boolean(a.error)) - Number(Boolean(b.error));
      return b.score - a.score || a.fills - b.fills || a.label.localeCompare(b.label);
    });
    let rank = 0;
    const rows = sorted.map(result => {
      const row = document.createElement("tr");
      const values = result.error ? ["—", result.label, result.error] :
        [++rank, result.label, ...[result.score, result.gross, result.costs, result.net, result.drawdown].map(money), result.fills];
      values.forEach((value, index) => {
        const cell = row.insertCell();
        cell.textContent = value;
        if (result.error && index === 2) {
          cell.colSpan = 6;
          cell.className = "unrated";
        }
      });
      return row;
    });
    $("comparison-body").replaceChildren(...rows);
    $("ratings-period").textContent = input.ticker + " · " + input.filename + " · " +
      input.bars[0].day + " – " + input.bars.at(-1).day + " · " + input.bars.length + " daily bars" +
      " · Strike increment " + input.step + " · Risk-free rate " + money(input.rate * 100) +
      "% · Cost per fill " + money(input.cost);
    $("ratings").hidden = false;
  }

  $("run").onclick = async () => {
    setBusy(true);
    try {
      if (!RULESET) throw new Error("Choose or upload a ruleset first.");
      updateRulesFromEditor();
      const input = await selectedHistory();
      const result = runWithRules(input, RULESET);
      const label = (rulesKey === "@local" ? $("rules-file").files[0]?.name : rulesKey) ||
        RULESET.name || "Loaded ruleset";
      let rating;
      try {
        rating = rateResult(result, RULESET.parameters, input.rate, input.cost);
      } catch (error) {
        rating = {error: error.message};
      }
      showSelectedRating(input, label + (RULESET_EDITED ? " (edited)" : ""), rating);
      if (typeof Plotly === "undefined") {
        status("Rating complete. The charts and trade table require Plotly, which did not load.", true);
      } else {
        for (const view of resultViews) view.hidden = false;
        renderThemedBacktest(result);
        status("Backtest complete for " + input.ticker + ".");
      }
    } catch (error) {
      status(error.message, true);
    } finally {
      setBusy(false);
    }
  };

  $("rate-all").onclick = async () => {
    setBusy(true);
    try {
      const input = await selectedHistory(), results = [];
      for (const item of catalog.rulesets) {
        status("Rating " + item.key + " for " + input.ticker + "…");
        try {
          const ruleset = await getData("rules", item.key);
          const result = runWithRules(input, ruleset);
          results.push({label: item.key, ...rateResult(result, ruleset.parameters, input.rate, input.cost)});
        } catch (error) {
          results.push({label: item.key, error: error.message});
        }
      }
      ratesTable(input, results);
      status("Rated " + results.filter(item => !item.error).length + " of " + results.length +
        " rulesets for " + input.ticker + ".");
    } catch (error) {
      status(error.message, true);
    } finally {
      setBusy(false);
    }
  };

  if (window.parent === window) return;
  new ResizeObserver(() => {
    window.parent.postMessage({type: "backtest-height", height: document.body.getBoundingClientRect().height}, dashboardOrigin);
  }).observe(document.body);
  setBusy(true);
  getData("catalog").then(async files => {
    catalog = files;
    const browseHistory = historySelect.querySelector('option[value="@browse"]');
    const browseRules = rulesSelect.querySelector('option[value="@browse"]');
    for (const key of catalog.histories) historySelect.add(new Option(key, key), browseHistory);
    for (const item of catalog.rulesets) {
      rulesSelect.add(new Option(item.label === item.key ? item.key : item.label + " · " + item.key, item.key), browseRules);
    }
    const initial = catalog.rulesets.find(item => item.key === "short_strangle_rules.json") || catalog.rulesets[0];
    if (initial) {
      rulesKey = initial.key;
      rulesSelect.value = initial.key;
      await loadRules(initial.key);
      status("Choose a daily CSV to backtest or rate the rulesets.");
    }
  }).catch(error => status(error.message, true)).finally(() => setBusy(false));
})();
</script>
"""


if __name__ == "__main__":
    main()
