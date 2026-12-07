#!/usr/bin/env python3
"""Serve a read-only short-strangle dashboard on the local machine."""

import argparse
import asyncio
import logging
import math
import os
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace
from typing import Iterable

from flask import Flask, Response, abort, jsonify, request

import short_strangle_spot_check as check


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DELTA_LEVELS = (0.05, 0.10, 0.20, 0.25, 0.40)
NORMAL = NormalDist()


def add_spot_check_arguments(parser: argparse.ArgumentParser, default_ruleset: Path) -> None:
    parser.add_argument("--ruleset", type=Path, default=default_ruleset, help="Path to the ruleset JSON to use")
    parser.add_argument("--symbol", help="Only inspect this underlying; default is all portfolio underlyings")
    parser.add_argument("--host", default=check.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=check.DEFAULT_PORT)
    parser.add_argument("--client-id", type=int, default=check.DEFAULT_CLIENT_ID)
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
    gamma: float | None = None
    vega: float | None = None
    delta_estimated: bool = False


def greek_value(greeks: object | None, name: str) -> float | None:
    value = getattr(greeks, name, None)
    return float(value) if check.valid_number(value) else None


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
    replacement_greeks: dict[str, object]

    @property
    def action_label(self) -> str:
        return f"CLOSE_HEDGE + {self.action}" if self.stock_shares else self.action


def review_group(
    ib: check.IB, symbol: str, legs: dict[str, DashboardLeg], args: argparse.Namespace,
    stock_positions: Iterable[object] = (),
) -> GroupReview:
    spot, historical_vol = check.request_underlying(ib, symbol, args)
    for leg in legs.values():
        greeks, premium, mid_price = check.request_model(ib, leg.contract, args.wait, args.exchange)
        leg.delta = greek_value(greeks, "delta")
        leg.delta_estimated = False
        if leg.delta is None:
            leg.delta = check.estimated_delta(leg.contract, spot, historical_vol, args.risk_free_rate)
            leg.delta_estimated = leg.delta is not None
        leg.theta = float(greeks.theta) if greeks is not None and check.valid_number(getattr(greeks, "theta", None)) else check.estimated_theta(
            leg.contract, spot, historical_vol, args.risk_free_rate
        )
        leg.implied_volatility = (
            float(greeks.impliedVolatility)
            if greeks is not None and check.valid_number(getattr(greeks, "impliedVolatility", None))
            else historical_vol
        )
        leg.underlying_price = float(greeks.undPrice) if greeks is not None and check.valid_number(getattr(greeks, "undPrice", None)) else spot
        leg.premium = premium
        leg.mid_price = mid_price
        leg.gamma = greek_value(greeks, "gamma")
        leg.vega = greek_value(greeks, "vega")

    contracts_by_expiry = {}

    def replacement_quotes(right, expiry, current_spot):
        if expiry not in contracts_by_expiry:
            contracts_by_expiry[expiry] = check.actual_contracts(
                ib, symbol, expiry, args.exchange, args.currency
            )
        contracts = [contract for contract in contracts_by_expiry[expiry] if contract.right.upper() == right]
        return check.chain_quotes(ib, contracts, args.wait, args.exchange, current_spot,
                                  historical_vol, args.risk_free_rate)

    def later_expiry(expiry, target):
        return check.next_later_expiry(
            ib, symbol, expiry, args.exchange, args.currency, target_expiry=target
        )

    review = propose_trade(legs, spot, historical_vol, args, stock_positions, later_expiry, replacement_quotes)
    for right, replacement in review.replacements.items():
        if replacement is not None and not replacement.delta_estimated:
            try:
                greeks, _, _ = check.request_model(ib, replacement.contract, args.wait, args.exchange)
                if greeks is not None:
                    review.replacement_greeks[right] = greeks
            except Exception:
                logging.exception("Additional Greeks unavailable for %s %s", symbol, right)
    return review


def propose_trade(legs, spot, historical_vol, args, stock_positions, later_expiry, replacement_quotes):
    rule_decision = check.decision(
        legs, spot, historical_vol, args.vol_spike_ratio, args.threat_delta,
        args.close_delta, args.hedge_max_call_delta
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
    if stock_shares:
        if action == "HEDGE":
            put = legs.get("P")
            untested_put_delta = abs(put.delta) if put and put.delta is not None else 0.0
            rights_to_replace = ["P", "C"] if untested_put_delta < check.SINGLE_LEG_KEEP_DELTA_MIN else ["C"]
            action = "REPOSITION"
            reasons = [reason for reason in reasons if not reason.startswith("buy stock to offset")]
            reasons.append(
                "an existing stock position already hedges this underlying; close it and reposition the short call instead of adding shares"
            )
        else:
            reasons.append(
                f"existing stock position ({stock_shares:+g} shares) must be closed with the advised option action; do not add to the hedge"
            )
    if spot is None:
        spot = next((leg.underlying_price for leg in legs.values() if leg.underlying_price is not None), None)
    replacements = {}
    replacement_issues = {}
    shared_roll_expiry = None
    if action == "ROLL":
        latest_current_expiry = max(leg.expiry for leg in legs.values())
        target_expiry = None
        if "risk_roll_delta" in check.shared_rules.PARAMETERS:
            target_expiry = (date.today() + timedelta(days=check.shared_rules.ENTRY_DTE)).strftime("%Y%m%d")
        shared_roll_expiry = later_expiry(latest_current_expiry, target_expiry)
    for right in rights_to_replace:
        leg = legs[right]
        replacements[right] = None
        replacement_expiry = shared_roll_expiry if action == "ROLL" else leg.expiry
        if not replacement_expiry:
            replacement_issues[right] = "no eligible monthly expiry"
            continue
        quotes = replacement_quotes(right, replacement_expiry, spot)
        target_delta = (
            check.LOW_DELTA_REPLACEMENT_TARGET
            if leg.delta is not None and abs(leg.delta) < check.SINGLE_LEG_KEEP_DELTA_MIN
            else args.target_delta
        )
        replacement = check.nearest_delta(quotes, right, target_delta)
        if replacement is not None:
            replacements[right] = replacement
            continue
        deltas = [quote.abs_delta for quote in quotes if quote.abs_delta is not None]
        if not quotes:
            detail = "IBKR returned no listed contracts for this expiry and side"
        elif not deltas:
            detail = f"no usable deltas for {len(quotes)} listed contracts"
        else:
            detail = (f"no |delta| <= {target_delta:.2f} among {len(deltas)} usable deltas "
                      f"across {len(quotes)} listed contracts; lowest |delta| {min(deltas):.3f}")
        replacement_issues[right] = detail
    hedge_shares = 0
    if action == "HEDGE":
        call = legs["C"]
        multiplier = int(getattr(call.contract, "multiplier", 100) or 100)
        hedge_shares = math.ceil(abs(call.delta) * abs(call.quantity) * multiplier)
    return GroupReview(
        spot, historical_vol, action, reasons, stock_shares, hedge_shares,
        replacements, replacement_issues, {},
    )


def multiplier(contract):
    value = getattr(contract, "multiplier", None)
    return float(value) if check.valid_number(value) and float(value) > 0 else 100.0


def delta_landmarks(leg, rate):
    """Invert the spot-check's Black–Scholes fallback at fixed expiry and IV."""
    volatility = leg.implied_volatility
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
        "right": leg.right,
        "strike": leg.strike,
        "expiry": check.parse_expiry(leg.expiry).isoformat(),
        "dte": leg.dte,
        "quantity": leg.quantity,
        "delta": check.signed_short_delta(leg),
        "deltaEstimated": leg.delta_estimated,
        "theta": leg.theta,
        "gamma": leg.gamma,
        "vega": leg.vega,
        "iv": leg.implied_volatility,
        "premium": leg.mid_price if leg.mid_price is not None else leg.premium,
        "premiumSource": "Bid/ask mid" if leg.mid_price is not None else "Quote fallback",
        "breached": check.is_strike_breach(leg, spot),
        "landmarks": delta_landmarks(leg, rate),
        "change": change,
    }


def position_details(legs, spot, rate, shares, changes):
    prices = [
        leg.mid_price if leg.mid_price is not None else leg.premium
        for leg in legs.values()
    ]
    share_deltas = [
        check.signed_short_delta(leg) * abs(leg.quantity) * multiplier(leg.contract)
        for leg in legs.values() if leg.delta is not None
    ]
    combo_delta = check.combo_position_delta(legs)
    theta = [leg.theta for leg in legs.values()]
    return {
        "legs": [leg_details(legs[right], spot, rate, changes.get(right)) for right in ("P", "C")],
        "shares": shares,
        "netDelta": sum(share_deltas) + shares if len(share_deltas) == len(legs) else None,
        "comboDelta": combo_delta + shares / multiplier(legs["P"].contract) if combo_delta is not None else None,
        "thetaSum": sum(theta) if all(value is not None for value in theta) else None,
        "move": check.implied_move_limits(spot, *prices),
    }


def review_details(account, symbol, legs, review, rate):
    updated = dict(legs)
    cash_flows = []
    changes = {}
    for right, quote in review.replacements.items():
        if quote is None:
            continue
        original = legs[right]
        updated[right] = DashboardLeg(
            quote.contract, original.quantity, delta=quote.delta, theta=quote.theta,
            implied_volatility=quote.implied_volatility, premium=quote.quote_price,
            mid_price=quote.mid_price, gamma=greek_value(review.replacement_greeks.get(right), "gamma"),
            vega=greek_value(review.replacement_greeks.get(right), "vega"),
            delta_estimated=quote.delta_estimated,
        )
        changes[right] = "Replace"
        if original.mid_price is not None and quote.mid_price is not None:
            cash_flows.append(abs(original.quantity) * (
                quote.mid_price * multiplier(quote.contract)
                - original.mid_price * multiplier(original.contract)
            ))

    proposed = None
    currency = legs["P"].contract.currency
    if not review.replacement_issues and (review.replacements or review.stock_shares or review.hedge_shares):
        shares = review.hedge_shares
        proposed = position_details(updated, review.spot, rate, shares, changes)
        for leg in proposed["legs"]:
            leg["change"] = leg["change"] or "Keep"
    return {
        "account": account,
        "symbol": symbol,
        "currency": currency,
        "spot": review.spot,
        "historicalVol": review.historical_vol,
        "action": review.action_label,
        "reasons": review.reasons,
        "current": position_details(legs, review.spot, rate, review.stock_shares, {}),
        "proposed": proposed,
        "issues": review.replacement_issues,
        "tradeShares": review.hedge_shares - review.stock_shares,
        "cashFlow": sum(cash_flows) if cash_flows and len(cash_flows) == len(review.replacements) else None,
        "replacementNeeded": bool(review.replacements),
    }


def portfolio_row(position):
    contract = position.contract
    return {
        "account": position.account,
        "symbol": contract.symbol,
        "description": contract.localSymbol or contract.symbol,
        "type": contract.secType,
        "currency": contract.currency,
        "quantity": float(position.position),
        "averageCost": float(position.avgCost) if check.valid_number(position.avgCost) else None,
    }


def option_pairs(options):
    """Keep the CLI's expiry matching while retaining duplicate expiry labels."""
    legs = [DashboardLeg(position.contract, float(position.position)) for position in options]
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
        expiry = check.parse_expiry(put.expiry)
        call = min(calls, key=lambda leg: abs((check.parse_expiry(leg.expiry) - expiry).days))
        calls.remove(call)
        yield put.symbol, f"P {put.expiry} / C {call.expiry}", {"P": put, "C": call}


def collect_live(args, progress):
    ib = check.IB()
    try:
        ib.connect(args.host, args.port, clientId=args.client_id, timeout=8, readonly=True)
        ib.RequestTimeout = 30
        ib.reqMarketDataType(args.market_data_type)
        positions = [
            position for position in ib.positions()
            if position.position and (not args.account or position.account == args.account)
            and (not args.symbol or position.contract.symbol.upper() == args.symbol.upper())
        ]
        if args.account and args.account not in ib.managedAccounts():
            raise ValueError("The selected account is unavailable on this IBKR connection.")
        stock = defaultdict(list)
        option_groups = defaultdict(list)
        for position in positions:
            contract = position.contract
            underlying = (position.account, contract.symbol.upper(), contract.currency)
            if contract.secType == "STK":
                stock[underlying].append(position)
            if contract.secType == "OPT" and position.position < 0:
                try:
                    check.parse_expiry(contract.lastTradeDateOrContractMonth)
                except ValueError:
                    continue
                option_groups[(*underlying, contract.tradingClass, multiplier(contract))].append(position)

        reviews = []
        warnings = []
        unpaired = 0
        for (account, _, currency, _, _), options in sorted(option_groups.items()):
            pairs = list(option_pairs(options))
            unpaired += len(options) - 2 * len(pairs)
            for symbol, expiry, legs in pairs:
                progress(f"Reviewing {symbol} · {expiry}")
                try:
                    group_args = argparse.Namespace(**vars(args))
                    group_args.currency = currency or args.currency
                    review = review_group(ib, symbol, legs, group_args, stock[(account, symbol, currency)])
                    reviews.append(review_details(account, symbol, legs, review, args.risk_free_rate))
                except Exception:
                    # Preserve the portfolio and the other reviews on a per-pair data failure.
                    warnings.append(f"{symbol} · {expiry} could not be reviewed. See the service log.")
                    logging.exception("IBKR review failed for %s %s", symbol, expiry)
        return {
            "positions": [portfolio_row(position) for position in positions],
            "reviews": reviews,
            "warnings": warnings,
            "unpaired": unpaired,
        }
    finally:
        ib.disconnect()


def collect_demo(args):
    spot, volatility = 184.72, 0.27
    expiry = check.shared_rules.next_monthly_expiry(date.today() + timedelta(days=29))

    def option(right, strike, expiration):
        return check.Option("DEMO", expiration, strike, right, "SMART",
                            multiplier="100", currency="USD")

    def make_leg(right, strike, delta, mid):
        contract = option(right, strike, expiry.strftime("%Y%m%d"))
        return DashboardLeg(contract, -2, delta=delta, theta=-0.047,
                            implied_volatility=volatility, underlying_price=spot,
                            mid_price=mid, gamma=0.019, vega=0.21)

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
                                 mid_price=mid, delta_estimated=True)
                for (strike, delta), mid in zip(strikes, (1.92, 1.15, 0.67))]

    legs = {"P": make_leg("P", 165, -0.16, 1.65), "C": make_leg("C", 191, 0.38, 4.65)}
    review = propose_trade(legs, spot, 0.23, args, (), later_expiry, replacement_quotes)
    return {
        "positions": [portfolio_row(SimpleNamespace(account="Demo", contract=leg.contract,
                                                    position=leg.quantity, avgCost=250))
                      for leg in legs.values()],
        "reviews": [review_details("Demo", "DEMO", legs, review, args.risk_free_rate)],
        "warnings": [],
        "unpaired": 0,
    }


def create_app(args):
    app = Flask(__name__, static_folder=None)
    lock = threading.Lock()
    startup = args.ruleset.expanduser().resolve()
    _, default_ruleset = available_rulesets(startup)
    state = {"status": "idle", "message": "", "snapshot": None, "updatedAt": None,
             "ruleset": default_ruleset, "snapshotRuleset": None}

    def progress(message):
        with lock:
            state["message"] = message

    def refresh(path, filename):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            try:
                config = load_spot_check_rules(args, path)
            except (OSError, ValueError, RuntimeError) as exc:
                app.logger.warning("Could not load ruleset %s: %s", path, exc)
                with lock:
                    state.update(status="error", message=f"Could not load ruleset {filename}.")
                return
            snapshot = collect_demo(config) if config.demo else collect_live(config, progress)
            with lock:
                state.update(status="ready", message="", snapshot=snapshot, snapshotRuleset=filename,
                             updatedAt=datetime.now(timezone.utc).isoformat())
        except Exception as exc:
            app.logger.exception("Portfolio refresh failed")
            message = (
                f"IBKR connection failed at {args.host}:{args.port}. Check TWS or Gateway and its API settings."
                if isinstance(exc, (ConnectionError, OSError, TimeoutError))
                else str(exc) if isinstance(exc, ValueError)
                else "Portfolio refresh failed. See the service log for details."
            )
            with lock:
                state.update(status="error", message=message)
        finally:
            loop.close()
            asyncio.set_event_loop(None)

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

    @app.get("/backtest")
    def backtest_page():
        html = (ROOT / "short_strangle_backtest.html").read_text(encoding="utf-8")
        head, end = html.rsplit("</body>", 1)
        return Response(head + BACKTEST_INTEGRATION + "</body>" + end, mimetype="text/html",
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
        rulesets, default = available_rulesets(startup)
        if request.method == "POST":
            # A request from this dashboard includes the custom header, which
            # prevents other origins from triggering IBKR work via a form.
            if request.headers.get("X-Dashboard-Refresh") != "1":
                return jsonify(error="Missing dashboard refresh header"), 403
            payload = request.get_json(silent=True) if request.is_json else {}
            if not isinstance(payload, dict):
                return jsonify(error="Invalid ruleset selection."), 400
            with lock:
                current = state["ruleset"]
                key = payload.get("ruleset", current if current in rulesets else default)
                if not isinstance(key, str) or key not in rulesets:
                    return jsonify(error="This ruleset is unavailable. Reload the page to update the list."), 400
                if state["status"] != "loading":
                    path, _ = rulesets[key]
                    filename = path.name if key == "@startup" else key
                    state.update(status="loading", message=f"Reviewing positions with {filename}", ruleset=key)
                    threading.Thread(target=refresh, args=(path, filename), daemon=True).start()
        with lock:
            return jsonify(**state, demo=args.demo, marketDataType=args.market_data_type,
                           deltaLevels=DELTA_LEVELS, defaultRuleset=default,
                           rulesets=[{"key": key, "name": name, "file": path.name if key == "@startup" else key}
                                     for key, (path, name) in rulesets.items()])

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_spot_check_arguments(parser, DATA_DIR / "short_strangle_rules.json")
    parser.add_argument("--web-port", type=int, default=8088)
    parser.add_argument("--account", help="Limit the portfolio to one IBKR account")
    parser.add_argument("--demo", action="store_true", help="Use sample positions without connecting to IBKR")
    args = parser.parse_args()
    try:
        load_spot_check_rules(args, args.ruleset.expanduser().resolve())
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"could not load ruleset {args.ruleset}: {exc}")
    create_app(args).run(host="127.0.0.1", port=args.web_port, threaded=True)


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Short Strangle Desk</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0c1119; --panel: #131b27; --inset: #0f1722; --line: #28374a;
    --text: #ebf0f9; --muted: #9cacc1; --dim: #8296b1;
    --blue: #79baff; --purple: #c5a6ff; --green: #31d6a0;
    --amber: #ffba68; --red: #ff7282;
    --mono: "Cascadia Mono", Consolas, monospace;
    font: 15px/1.45 "Segoe UI", Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body { margin: 0; min-width: 290px; background: var(--bg); color: var(--text); }
  body > header { border-bottom: 1px solid var(--line); background: #101723; }
  .bar, main, .workspace-tabs { width: min(1540px, 100%); margin: auto; padding-inline: clamp(14px, 3vw, 46px); }
  .bar { min-height: 74px; display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .brand, .connection, .heading, .card-head, .strike-row, .card-tags { display: flex; align-items: center; gap: 12px; }
  .brand strong { font-size: 15px; letter-spacing: .12em; text-transform: uppercase; }
  .logo { width: 34px; height: 34px; display: grid; place-items: center; border: 1px solid #375d7f; border-radius: 9px; color: var(--blue); background: #16283a; font: bold 22px var(--mono); }
  .connection { flex-wrap: wrap; justify-content: flex-end; color: var(--muted); font-size: 13px; }
  .workspace-tabs { display: flex; flex-wrap: wrap; gap: 7px; padding-block: 0 11px; }
  .workspace-tabs button { background: transparent; color: var(--muted); }
  .workspace-tabs button[aria-selected="true"] { background: #1b2a3c; color: var(--text); border-color: #52779c; }
  #backtest-workspace { margin-top: 20px; }
  #backtest-frame { display: block; width: 100%; min-height: 560px; border: 1px solid var(--line); border-radius: 11px; }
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
  .heading { justify-content: space-between; align-items: end; margin-bottom: 21px; flex-wrap: wrap; }
  .heading p { color: var(--muted); margin-top: 6px; }
  .filters { display: flex; flex-wrap: wrap; gap: 12px; min-width: 0; }
  .picker { display: grid; gap: 5px; max-width: 100%; }
  .picker select { max-width: min(360px, 100%); }
  .label { font-size: 11px; font-weight: 700; letter-spacing: .095em; text-transform: uppercase; color: var(--muted); }
  .tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 15px; }
  .tile, .card, .portfolio, .notice {
    border-radius: 11px; border: 1px solid var(--line); background: var(--panel);
  }
  .tile { display: grid; gap: 4px; padding: 12px 15px; }
  .tile strong { font: 600 clamp(14px, 1.8vw, 21px) var(--mono); overflow-wrap: anywhere; }
  .notice { padding: 12px 15px; margin-bottom: 15px; color: var(--muted); }
  .notice.error { border-color: #884655; color: #ffb4bc; }
  .panels { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 15px; align-items: stretch; }
  .card { min-width: 0; border-top-color: #476480; overflow: hidden; }
  .card.proposed { border-top-color: #458470; }
  .card-head { padding: 16px 18px; justify-content: space-between; flex-wrap: wrap; border-bottom: 1px solid var(--line); }
  .badge { display: inline-flex; align-items: center; font: 600 11px var(--mono); border: 1px solid var(--line); border-radius: 6px; color: var(--muted); background: var(--inset); padding: 4px 8px; }
  .badge.action { color: var(--green); border-color: #2d635b; }
  .badge.alert { color: var(--amber); border-color: #715439; }
  .badge.breach, .negative { color: var(--red); }
  .positive { color: var(--green); }
  .dial { position: relative; background: radial-gradient(ellipse at 50% 86%, #1b2939, transparent 64%), #101823; }
  canvas { width: 100%; height: auto; display: block; aspect-ratio: 2.12; }
  .spot { pointer-events: none; position: absolute; text-align: center; inset: 79% 0 auto; display: grid; gap: 2px; }
  .spot strong { font: 700 clamp(21px, 3.5vw, 41px)/1 var(--mono); letter-spacing: -.055em; }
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
  .action-copy p + p { margin-top: 5px; }
  .empty { color: var(--muted); padding: 26px 18px; }
  .empty .action-copy { border-top: 0; padding-top: 0; }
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
    .tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); }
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
    <div class="brand"><span class="logo" aria-hidden="true">Δ</span><strong>Strangle Desk</strong></div>
    <div class="connection" id="position-connection">
      <span class="feed" id="feed">IBKR</span>
      <button id="refresh" type="button">Refresh positions</button>
    </div>
  </div>
  <nav class="workspace-tabs" role="tablist" aria-label="Strangle Desk views">
    <button id="positions-tab" type="button" role="tab" aria-controls="positions-workspace" aria-selected="true">Positions</button>
    <button id="backtest-tab" type="button" role="tab" aria-controls="backtest-workspace" aria-selected="false" tabindex="-1">Backtest</button>
  </nav>
</header>
<main id="positions-workspace" role="tabpanel" aria-labelledby="positions-tab">
  <div class="heading">
    <div><h1>Short strangle monitor</h1><p id="as-of">Waiting for portfolio snapshot</p></div>
    <div class="filters">
      <label class="picker"><span class="label">Ruleset</span><select id="ruleset" disabled></select></label>
      <label class="picker" id="picker" hidden><span class="label">Position</span><select id="group"></select></label>
    </div>
  </div>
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
<script>
"use strict";
const $ = id => document.getElementById(id);
const escape = value => String(value ?? "—").replace(/[&<>"']/g, char =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
const numeric = value => typeof value === "number" && Number.isFinite(value);
const num = (value, digits = 2) => numeric(value) ? value.toLocaleString(undefined,
  {minimumFractionDigits: digits, maximumFractionDigits: digits}) : "—";
const signed = (value, digits = 3) => numeric(value) ? (value > 0 ? "+" : "") + num(value, digits) : "—";
const qty = value => numeric(value) ? value.toLocaleString(undefined, {maximumFractionDigits: 4}) : "—";
const percent = value => numeric(value) ? num(value * 100, 1) + "%" : "—";
const rightName = right => right === "P" ? "Put" : "Call";
const rightClass = right => right === "P" ? "put" : "call";
const marketTypes = {1: "Live", 2: "Frozen", 3: "Delayed", 4: "Delayed-frozen"};
let snapshot, renderedAt, selectedKey, timer, levels = [], charts = [];

function groupKey(group) {
  return JSON.stringify([group.account, group.symbol, group.currency,
    ...group.current.legs.map(leg => [leg.right, leg.expiry, leg.strike])]);
}

function table(headers, rows, label) {
  return '<table aria-label="' + label + '"><thead><tr>' +
    headers.map(header => '<th scope="col">' + header + '</th>').join("") +
    '</tr></thead><tbody>' + rows.map(row => '<tr>' +
      row.map((field, index) => index ? '<td>' + field + '</td>' :
        '<th scope="row">' + field + '</th>').join("") + '</tr>').join("") +
    '</tbody></table>';
}

function showPortfolio() {
  const {positions, reviews, warnings, unpaired} = snapshot;
  $("portfolio").hidden = false;
  $("portfolio").open = !reviews.length;
  $("portfolio-title").textContent = 'IBKR positions · ' + positions.length +
    (unpaired ? ' · ' + unpaired + ' unmatched short option legs' : '');
  $("portfolio-table").innerHTML = positions.length ? table(
    ["Instrument", "Type", "Quantity", "Avg cost", "Currency", "Account"],
    positions.map(position => [escape(position.description), escape(position.type), qty(position.quantity),
      num(position.averageCost), escape(position.currency), escape(position.account)]),
    "IBKR portfolio"
  ) : '<p class="empty">No open positions matched this view.</p>';
  if (warnings.length) {
    $("portfolio-table").insertAdjacentHTML("afterbegin", '<ul>' +
      warnings.map(warning => '<li>' + escape(warning) + '</li>').join("") + '</ul>');
  }
  const select = $("group");
  select.replaceChildren(...reviews.map((group, index) => new Option(
    group.symbol + ' · ' + expiries(group) + ' · ' + group.account, index
  )));
  const oldIndex = reviews.findIndex(group => groupKey(group) === selectedKey);
  select.selectedIndex = oldIndex < 0 && reviews.length ? 0 : oldIndex;
  $("picker").hidden = reviews.length <= 1;
  renderReview();
}

function expiries(group) {
  return [...new Set(group.current.legs.map(leg => leg.expiry))].join(" / ");
}

function tradeCopy(group) {
  const {tradeShares, replacementNeeded, cashFlow, currency, issues, action, reasons} = group;
  const messages = [];
  if (tradeShares) {
    const side = tradeShares < 0 ? "Sell" : group.current.shares < 0 ? "Buy to cover" : "Buy";
    messages.push(side + ' ' + qty(Math.abs(tradeShares)) + ' ' + escape(group.symbol) + ' shares');
  }
  if (replacementNeeded) {
    messages.push(numeric(cashFlow) ? 'Estimated option ' + (cashFlow >= 0 ? "credit" : "debit") +
      ' <strong>' + num(Math.abs(cashFlow)) + ' ' + escape(currency) + '</strong> at bid/ask mids' :
      'Option cash flow unavailable · bid/ask mids required for all changed legs');
    for (const [right, issue] of Object.entries(issues)) {
      messages.push(rightName(right) + ' replacement unavailable · ' + escape(issue));
    }
  } else if (!tradeShares) {
    messages.push(action.includes("CLOSE_REVIEW") ? "Review the position before closing." :
      reasons.some(reason => reason.includes("delta unavailable")) ? "Option delta data is unavailable for this review." :
      "No trade proposed for this snapshot.");
  }
  return '<div class="action-copy">' + messages.map(message => '<p>' + message + '</p>').join("") +
    (reasons.length ? '<ul>' + reasons.map(reason => '<li>' + escape(reason) + '</li>').join("") + '</ul>' : "") + '</div>';
}

function renderReview() {
  charts = [];
  const group = snapshot?.reviews[$("group").selectedIndex];
  if (!group) {
    $("review").innerHTML = '<div class="notice">No matched short put and call pairs available for review.</div>';
    return;
  }
  selectedKey = groupKey(group);
  const {symbol, currency, account, spot, action, current, proposed, historicalVol} = group;
  const minDte = Math.min(...current.legs.map(leg => leg.dte));
  const items = [["Underlying", escape(symbol) + ' · ' + escape(currency)], ["Account", escape(account)],
    ["Nearest expiry", minDte + ' DTE'], ["Historical vol", percent(historicalVol)]];
  const tiles = '<div class="tiles">' + items.map(([label, value]) =>
    '<div class="tile"><span class="label">' + label + '</span><strong>' + value + '</strong></div>').join("") + '</div>';
  $("review").innerHTML = tiles + '<div class="panels">' +
    card("Current position", group, current, false) + card("Proposed trade", group, proposed, true) +
    '</div><p class="model-note">Delta markers show estimated underlying prices for the listed absolute deltas, using each leg’s volatility and time to expiration. The spot needle uses the same price scale across both dials. Leg Δ is signed for the short position. Θ, Γ and Vega are per-share option Greeks. * Historical-volatility delta estimate.</p>' +
    (current.shares && snapshot.reviews.some(other => other !== group && other.account === account &&
      other.symbol === symbol && other.currency === currency) ?
      '<p class="model-note">This stock position is shared with other reviews for the same underlying and account. Share-equivalent deltas across these reviews overlap.</p>' : "");
  const range = dialRange(spot, [current, proposed].filter(Boolean));
  charts = [...$("review").querySelectorAll("canvas")].map(canvas =>
    ({canvas, position: canvas.id === "current-dial" ? current : proposed, spot, range}));
  redraw();
}

function card(title, group, position, proposed) {
  const {spot, currency, action} = group;
  const copy = proposed ? tradeCopy(group) : "";
  const badge = proposed
    ? '<span class="badge ' + (action === "HOLD" ? "" : "alert") + '">' + escape(action.replaceAll("_", " ")) + '</span>'
    : '<span class="badge">AT SNAPSHOT</span>';
  const start = '<section class="card' + (proposed ? ' proposed' : '') + '"><div class="card-head">' +
    '<h2>' + title + '</h2><div class="card-tags">' + badge + '</div></div>';
  if (!position) return start + '<div class="empty">' + copy + '</div></section>';
  const canvasId = proposed ? "proposed-dial" : "current-dial";
  const dial = '<div class="dial"><canvas id="' + canvasId + '" role="img" aria-label="Spot ' + num(spot) +
    ', put strike ' + num(position.legs[0].strike) + ', call strike ' + num(position.legs[1].strike) +
    '. Delta marker prices are listed below."></canvas><div class="spot"><span class="label">Spot · ' +
    escape(currency) + '</span><strong>' + num(spot) + '</strong></div></div>';
  const strikes = '<div class="strike-row">' + position.legs.map(leg =>
    '<div class="strike"><span class="' + rightClass(leg.right) + '">' + rightName(leg.right) +
    ' strike</span><b>' + num(leg.strike) + '</b><small' + (leg.breached ? ' class="negative" title="Short strike breached"' : '') +
    '>Δ ' + signed(leg.delta) + (leg.deltaEstimated ? '*' : '') + '</small>' +
    '</div>').join("") + '</div>';
  const legs = table(["Leg / expiry", "Qty", "Δ", "Θ/day", "Γ", "Vega", "IV", "Premium"],
    position.legs.map(leg => [
      '<span class="' + rightClass(leg.right) + '">' + rightName(leg.right) + '</span>' +
        (leg.change ? ' · ' + escape(leg.change) : '') + '<small>' + escape(leg.expiry) + '</small>',
      qty(leg.quantity), signed(leg.delta) + (leg.deltaEstimated ? '*' : ''), signed(leg.theta, 4),
      num(leg.gamma, 4), num(leg.vega, 4), percent(leg.iv),
      '<span title="' + escape(leg.premiumSource) + '">' + num(leg.premium) + '</span>'
    ]), "Leg Greeks");
  const landmarks = '<details class="landmarks"><summary>Estimated spot by |Δ|</summary><div class="details">' +
    table(["Short leg", ...levels.map(level => level.toFixed(2))], position.legs.map(leg => [
      '<span class="' + rightClass(leg.right) + '">' + rightName(leg.right) + '</span>',
      ...levels.map(level => num(leg.landmarks.find(item => item.delta === level)?.spot))
    ]), "Estimated spot prices by absolute option delta") + '</div></details>';
  const metrics = '<div class="metrics"><span>Net Δ (shares) <b>' + signed(position.netDelta, 1) +
    '</b></span><span>Combo Δ <b>' + signed(position.comboDelta) +
    '</b></span><span>ΣΘ/day <b>' + signed(position.thetaSum, 4) +
    '</b></span><span>Implied move <b>' + (position.move ? position.move.map(value => num(value)).join(' – ') : '—') +
    '</b></span>' + (position.shares || group.current.shares ? '<span>Stock <b>' + qty(position.shares) + ' shares</b></span>' : '') + '</div>';
  return start + dial + strikes + '<div class="card-body"><div class="details">' + legs + '</div>' +
    metrics + landmarks + copy + '</div></section>';
}

function dialRange(spot, positions) {
  const prices = positions.flatMap(position => position.legs.flatMap(leg =>
    [leg.strike, ...leg.landmarks.map(marker => marker.spot)])).filter(numeric);
  if (numeric(spot) && spot > 0) prices.push(spot);
  const low = Math.min(...prices), high = Math.max(...prices);
  const pad = Math.max((high - low) * 0.10, high * 0.01);
  return [Math.max(0, low - pad), high + pad];
}

function redraw() {
  for (const chart of charts) drawDial(chart);
}

function drawDial({canvas, position, spot, range}) {
  const {width, height} = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);
  const compact = width < 440;
  const x = width / 2, y = height * 0.72;
  const radius = Math.max(12, Math.min(width * 0.35, y - (compact ? 34 : 43)));
  const [low, high] = range;
  const [put, call] = position.legs;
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
  arc(Math.PI, 2 * Math.PI, radius - arcWidth - 8, "#233449", 1);
  for (const leg of position.legs) {
    line(angle(leg.strike), radius - arcWidth / 2 - 7, radius + arcWidth / 2 + 5, "#ffb9c3", 2);
  }

  const placed = [];
  const fontSize = compact ? 9 : 11;
  ctx.font = '600 ' + fontSize + 'px Consolas, monospace';
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const points = position.legs.flatMap(leg => leg.landmarks.map(marker => ({...marker, right: leg.right})))
    .sort((a, b) => a.spot - b.spot);
  for (const marker of points) {
    const a = angle(marker.spot);
    const color = marker.right === "P" ? "#8cc5ff" : "#cbb1ff";
    line(a, radius + arcWidth / 2 + 2, radius + arcWidth / 2 + 9, color, 1.5);
    const label = marker.delta.toFixed(2);
    const labelWidth = ctx.measureText(label).width + 4;
    for (const lane of [0, 1, 2, 3]) {
      const [lx, ly] = xy(a, radius + arcWidth / 2 + 16 + lane * 11);
      if (ly < fontSize / 2 || lx < labelWidth / 2 || lx > width - labelWidth / 2 ||
          placed.some(([px, py]) => Math.abs(px - lx) < labelWidth && Math.abs(py - ly) < fontSize + 1)) continue;
      if (lane) line(a, radius + arcWidth / 2 + 9, radius + arcWidth / 2 + 11 + lane * 11, "#56708d", 0.8);
      ctx.fillStyle = color;
      ctx.fillText(label, lx, ly);
      placed.push([lx, ly]);
      break;
    }
  }
  if (numeric(spot) && spot > 0) {
    const a = angle(spot);
    const [tx, ty] = xy(a, radius - 7);
    const [ax, ay] = xy(a - Math.PI / 2, 6);
    const [bx, by] = xy(a + Math.PI / 2, 6);
    ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(tx, ty); ctx.lineTo(bx, by); ctx.closePath();
    ctx.fillStyle = "#edf5ff"; ctx.fill();
    ctx.beginPath(); ctx.arc(x, y, 7, 0, 2 * Math.PI);
    ctx.fillStyle = "#162437"; ctx.fill(); ctx.strokeStyle = "#d5e6fb"; ctx.lineWidth = 2; ctx.stroke();
  }
  ctx.fillStyle = "#9cacc1"; ctx.textBaseline = "top";
  ctx.fillText(num(low), x - radius, y + 11);
  ctx.fillText(num(high), x + radius, y + 11);
}

async function load(startRefresh = false, ruleset) {
  clearTimeout(timer);
  const selector = $("ruleset");
  $("refresh").disabled = true;
  selector.disabled = true;
  try {
    const response = await fetch("/api/portfolio", startRefresh ?
      {method: "POST", headers: {"X-Dashboard-Refresh": "1", "Content-Type": "application/json"},
       body: JSON.stringify({ruleset})} : {});
    const state = await response.json();
    if (!response.ok) throw new Error(state.error || "Portfolio request failed.");
    selector.replaceChildren(...state.rulesets.map(item => new Option(
      item.name === item.file ? item.file : item.name + " · " + item.file, item.key
    )));
    selector.value = state.rulesets.some(item => item.key === state.ruleset) ? state.ruleset : state.defaultRuleset;
    const feed = $("feed"), notice = $("notice");
    feed.textContent = state.demo ? "Demo data" : "IBKR · " + marketTypes[state.marketDataType];
    feed.dataset.status = state.status;
    notice.hidden = state.status === "ready";
    notice.classList.toggle("error", state.status === "error");
    notice.textContent = state.message + (state.status === "error" && state.snapshot ? " Showing the last snapshot." : "");
    if (state.snapshot && renderedAt !== state.updatedAt) {
      levels = state.deltaLevels;
      snapshot = state.snapshot;
      renderedAt = state.updatedAt;
      $("as-of").textContent = "Snapshot " + new Date(state.updatedAt).toLocaleString() +
        " · " + state.snapshotRuleset;
      showPortfolio();
    }
    if (state.status === "idle") {
      await load(true, selector.value);
    } else if (state.status === "loading") {
      timer = setTimeout(load, 850);
    } else {
      $("refresh").disabled = false;
      selector.disabled = false;
    }
  } catch (error) {
    $("notice").hidden = false;
    $("notice").classList.add("error");
    $("notice").textContent = error.message || "Could not reach the portfolio service. Refresh to retry.";
    $("refresh").disabled = false;
    selector.disabled = !selector.options.length;
  }
}

$("group").addEventListener("change", renderReview);
$("refresh").addEventListener("click", () => load(true, $("ruleset").value || undefined));
$("ruleset").addEventListener("change", event => load(true, event.target.value));
window.addEventListener("resize", redraw);

const workspaceViews = ["positions", "backtest"];
let portfolioStarted = false;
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
  if (view === "positions") {
    if (!portfolioStarted) {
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
<style>
  .service-source { margin-bottom: 0; }
  .service-source select { font: inherit; max-width: min(100%, 340px); padding: 8px; border: 1px solid #bdc8d2; border-radius: 6px; }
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
  @media (max-width: 560px) { body { padding: 13px; } }
</style>
<template id="service-controls">
  <section class="bar controls service-source" aria-label="Backtest data">
    <label class="field">Daily history from data<select id="service-history"><option value="">Use uploaded CSV</option></select></label>
    <label class="field">Ticker<input id="service-ticker" type="text" placeholder="e.g. MPWR" autocomplete="off"></label>
    <label class="field rules-file-field">Ruleset from data<select id="service-rules"><option value="">Use uploaded JSON</option></select></label>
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
<script>
(() => {
  const controls = document.querySelector(".controls");
  controls.before($("service-controls").content.cloneNode(true));
  controls.after($("service-ratings").content.cloneNode(true));
  const resultViews = [document.querySelector("nav.tabs"), $("chart-view"), $("table-view")];
  for (const view of resultViews) view.hidden = true;
  $("status").setAttribute("role", "status");
  $("status").setAttribute("aria-live", "polite");
  const historySelect = $("service-history"), rulesSelect = $("service-rules"), tickerInput = $("service-ticker");
  const dashboardOrigin = new URL(location.href).origin;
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
    if (event.source !== window.parent || event.origin !== dashboardOrigin ||
        event.data?.type !== "backtest-data-result") return;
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

  function guessTicker(filename) {
    const file = filename.split("/").at(-1).replace(/\.csv$/i, "");
    tickerInput.value = file.replace(/[_-](?:\d+[dmw]|daily)(?:[_-].*)?$/i, "").toUpperCase();
  }

  historySelect.addEventListener("change", () => {
    if (!historySelect.value) return;
    $("file").value = "";
    guessTicker(historySelect.value);
  });
  $("file").addEventListener("change", () => {
    if (!$("file").files[0]) return;
    historySelect.value = "";
    guessTicker($("file").files[0].name);
  });

  async function loadRules(key) {
    applyRuleset(await getData("rules", key));
    $("rules-summary").open = false;
  }
  rulesSelect.addEventListener("change", async () => {
    if (loading) return;
    if (!rulesSelect.value) {
      $("rules-file").click();
      return;
    }
    setBusy(true);
    try {
      await loadRules(rulesSelect.value);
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
    if (!$("rules-file").files[0]) return;
    rulesSelect.value = "";
    setBusy(true);
    try {
      await loadUploadedRules();
    } finally {
      setBusy(false);
    }
  };

  async function selectedHistory() {
    const file = $("file").files[0];
    const filename = historySelect.value || file?.name;
    if (!filename) throw new Error("Choose daily history from data or upload a daily OHLC CSV.");
    if (!tickerInput.value.trim()) guessTicker(filename);
    const ticker = tickerInput.value.trim().toUpperCase();
    const step = $("step").valueAsNumber, rate = $("rate").valueAsNumber, cost = $("fill-cost").valueAsNumber;
    if (!Number.isFinite(step) || step <= 0) throw new Error("Enter a positive strike increment.");
    if (!Number.isFinite(rate)) throw new Error("Enter a valid risk-free rate.");
    if (!Number.isFinite(cost) || cost < 0) throw new Error("Enter a nonnegative cost per fill.");
    const text = historySelect.value ? await getData("history", historySelect.value) : await file.text();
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
      const label = (rulesSelect.value || RULESET.name || "Uploaded ruleset") + (RULESET_EDITED ? " (edited)" : "");
      let rating;
      try {
        rating = rateResult(result, RULESET.parameters, input.rate, input.cost);
      } catch (error) {
        rating = {error: error.message};
      }
      showSelectedRating(input, label, rating);
      if (typeof Plotly === "undefined") {
        status("Rating complete. The charts and trade table require Plotly, which did not load.", true);
      } else {
        for (const view of resultViews) view.hidden = false;
        render(result);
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
    for (const key of catalog.histories) historySelect.add(new Option(key, key));
    for (const item of catalog.rulesets) {
      rulesSelect.add(new Option(item.label === item.key ? item.key : item.label + " · " + item.key, item.key));
    }
    const initial = catalog.rulesets.find(item => item.key === "short_strangle_rules.json") || catalog.rulesets[0];
    if (initial) {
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
