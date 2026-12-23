#!/usr/bin/env python3
"""Approximate one-year daily-bar backtest for the short-strangle rules.

This is intentionally separate from the live IBKR scanner.  It consumes the
CSV written by ``ibkr_historical.py`` and estimates option prices/Greeks with
Black-Scholes because historical option-chain quotes are not available.

The result is directional and comparative, not an execution-quality P&L:
daily OHLC bars cannot show the exact intraday alert, fill, spread, or IV.
"""

from __future__ import annotations

import argparse
import csv
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Sequence

import short_strangle_rules as shared_rules
from short_strangle_rules import (
    configure_ruleset as activate_ruleset,
    classify_position,
    next_monthly_expiry,
)


NORM = NormalDist()


@dataclass(frozen=True)
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float


@dataclass
class Leg:
    right: str
    strike: float
    expiry: date
    quantity: int = -1


@dataclass
class Trade:
    day: date
    action: str
    leg: str
    expiry: date | None
    strike: float | None
    delta: float | None
    price: float | None
    spot: float
    cash_flow: float
    note: str
    total_delta: float | None = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Approximate daily-bar backtest for the short-strangle rules.",
        epilog="With no date flags, a fitted ruleset replays its saved dates on the fitted CSV.",
    )
    parser.add_argument("csv", type=Path, help="OHLC CSV from ibkr_historical.py")
    parser.add_argument("--ruleset", type=Path, default=shared_rules.RULESET_PATH,
                        help="Ruleset JSON to use (default: selected by SHORT_STRANGLE_RULESET or repository ruleset)")
    parser.add_argument("--start", "--start-date", help="Backtest start date YYYY-MM-DD (default: fit window or last year)")
    parser.add_argument("--end", help="Backtest end date YYYY-MM-DD; default is latest date in the CSV")
    parser.add_argument("--entry-dte", type=int, help="Calendar DTE for each new strangle")
    parser.add_argument("--entry-delta", type=float, help="Absolute delta target for new legs")
    parser.add_argument("--alert-delta", type=float, help="General action alert delta")
    parser.add_argument("--threat-delta", type=float, help="Long-DTE threatened-leg delta")
    parser.add_argument("--close-review-delta", type=float, help="Temporary-close review delta")
    parser.add_argument("--replacement-delta", type=float, help="Target delta for replacement legs")
    parser.add_argument("--risk-free-rate", type=float, default=0.05)
    parser.add_argument("--vol-window", type=int, help="Rolling realized volatility window in bars")
    parser.add_argument("--vol-baseline-window", type=int, help="Baseline volatility window in bars")
    parser.add_argument("--vol-spike-ratio", type=float)
    parser.add_argument("--hedge-max-call-delta", type=float,
                        help="Accepted for compatibility; OHLC backtests do not open stock hedges")
    parser.add_argument("--strike-step", type=float, default=5.0, help="Synthetic option strike increment (default: 5)")
    parser.add_argument("--multiplier", type=int)
    parser.add_argument("--shares-per-contract", type=int)
    parser.add_argument("--cost-per-trade", type=float,
                        help="Estimated cost per ledger row (default: fitted cost for this ruleset, or zero)")
    args = parser.parse_args()
    try:
        args.ruleset = args.ruleset.expanduser().resolve()
        ruleset = activate_ruleset(args.ruleset)
        parameters = ruleset["parameters"]
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"could not load ruleset {args.ruleset}: {exc}")
    fit = ruleset.get("optimization_result")
    args.optimization_result = fit if isinstance(fit, dict) else {}
    if args.cost_per_trade is None:
        args.cost_per_trade = args.optimization_result.get("cost_per_trade", 0.0)
    if type(args.cost_per_trade) not in (int, float) or not math.isfinite(args.cost_per_trade) or args.cost_per_trade < 0:
        parser.error("cost per trade must be finite and nonnegative")
    for destination in (
        "entry_dte", "entry_delta", "alert_delta", "threat_delta", "close_review_delta",
        "replacement_delta", "vol_window", "vol_baseline_window", "vol_spike_ratio",
        "multiplier", "shares_per_contract",
    ):
        if getattr(args, destination) is None:
            key = "contract_multiplier" if destination == "multiplier" else destination
            setattr(args, destination, parameters[key])
    for destination in ("entry_dte", "vol_window", "vol_baseline_window", "multiplier", "shares_per_contract"):
        setattr(args, destination, int(getattr(args, destination)))
    return args


def read_bars(path: Path) -> list[Bar]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = csv.DictReader(handle)
        bars = []
        for row in rows:
            timestamp = str(row["timestamp"])[:10]
            bars.append(Bar(
                day=datetime.strptime(timestamp, "%Y-%m-%d").date(),
                open=float(row["open"]), high=float(row["high"]),
                low=float(row["low"]), close=float(row["close"]),
            ))
    return sorted({bar.day: bar for bar in bars}.values(), key=lambda bar: bar.day)


def select_period(bars: list[Bar], args: argparse.Namespace) -> list[Bar]:
    if not bars:
        raise ValueError("CSV contains no daily bars")
    start_date, end_date = args.start, args.end
    fit = getattr(args, "optimization_result", {})
    fitted_csv = fit.get("dataset")
    if start_date is None and end_date is None and fitted_csv and fitted_csv == args.csv.name:
        # Older optimizer output evaluated the full CSV and recorded only its name.
        start_date = fit.get("start") or bars[0].day.isoformat()
        end_date = fit.get("end") or bars[-1].day.isoformat()
    end = date.fromisoformat(end_date) if end_date else bars[-1].day
    start = date.fromisoformat(start_date) if start_date else end - timedelta(days=365)
    selected = [bar for bar in bars if start <= bar.day <= end]
    if len(selected) < 2:
        raise ValueError("The selected period must contain at least two daily bars")
    return selected


def volatility_warmup(all_bars: list[Bar], selected: list[Bar], args: argparse.Namespace) -> list[Bar]:
    window = max(args.vol_window, args.vol_baseline_window)
    if len(selected) >= window + 2:
        return []

    first_day = selected[0].day
    warmup = [bar for bar in all_bars if bar.day < first_day][-window:]
    if len(warmup) + len(selected) < args.vol_window + 2:
        raise ValueError(f"The CSV needs at least {args.vol_window + 1} daily closes before the final backtest bar "
                         "to calculate pricing volatility")
    return warmup


def log_returns(bars: list[Bar]) -> list[float]:
    return [math.log(current.close / previous.close) for previous, current in zip(bars, bars[1:])]


def realized_vol(bars: list[Bar], window: int) -> float | None:
    if len(bars) < window + 1:
        return None
    returns = log_returns(bars[-(window + 1):])
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / max(1, len(returns) - 1)
    return math.sqrt(variance * 252.0)


def norm_cdf(value: float) -> float:
    return NORM.cdf(value)


def bs_values(spot: float, strike: float, years: float, volatility: float,
              rate: float, right: str) -> tuple[float, float, float]:
    """Return option price, delta, and theta per share per day."""
    years = max(years, 1.0 / 365.0)
    volatility = max(volatility, 1e-6)
    root = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * volatility ** 2) * years) / (volatility * root)
    d2 = d1 - volatility * root
    discount = math.exp(-rate * years)
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    common_theta = -(spot * pdf * volatility) / (2.0 * root)
    if right == "C":
        price = spot * norm_cdf(d1) - strike * discount * norm_cdf(d2)
        delta = norm_cdf(d1)
        theta = common_theta - rate * strike * discount * norm_cdf(d2)
    else:
        price = strike * discount * norm_cdf(-d2) - spot * norm_cdf(-d1)
        delta = norm_cdf(d1) - 1.0
        theta = common_theta + rate * strike * discount * norm_cdf(-d2)
    return price, delta, theta / 365.0


def round_strike(value: float, step: float, direction: str) -> float:
    units = value / step
    if direction == "down":
        return math.floor(units) * step
    return math.ceil(units) * step


def choose_strike(spot: float, expiry: date, day: date, volatility: float,
                  target_delta: float, right: str, args: argparse.Namespace,
                  enforce_cap: bool = True) -> tuple[float, float, float]:
    """Find the nearest outward strike to target without a fixed search window."""
    years = max((expiry - day).days, 1) / 365.0
    if right == "P":
        center = round_strike(spot, args.strike_step, "down")
        direction = -1
        max_offset = max(0, math.ceil(center / args.strike_step) - 1)
    else:
        center = round_strike(spot, args.strike_step, "up")
        direction = 1
        max_offset = 2**52

    def evaluate(offset: int) -> tuple[float, float, float] | None:
        strike = center + direction * args.strike_step * offset
        if strike <= 0 or not math.isfinite(strike):
            return None
        _, delta, theta = bs_values(
            spot, strike, years, volatility, args.risk_free_rate, right,
        )
        return strike, delta, theta

    first = evaluate(0)
    if first is None:
        raise ValueError(f"Could not find a positive {right} strike at or below delta {target_delta}")
    if abs(first[1]) <= target_delta:
        boundary = 0
    else:
        low = 0
        high = 1
        found = False
        while high <= max_offset:
            candidate = evaluate(high)
            if candidate is not None and abs(candidate[1]) <= target_delta:
                found = True
                break
            low = high
            if high == max_offset:
                break
            high = min(high * 2, max_offset) if right == "P" else high * 2
        if not found and enforce_cap:
            raise ValueError(f"Could not find a {right} strike at or below delta {target_delta}")
        if found:
            while high - low > 1:
                middle = (low + high) // 2
                candidate = evaluate(middle)
                if candidate is not None and abs(candidate[1]) <= target_delta:
                    high = middle
                else:
                    low = middle
            boundary = high
        else:
            boundary = max_offset

    offsets = {boundary}
    if boundary > 0:
        offsets.add(boundary - 1)
    candidates = []
    for offset in offsets:
        candidate = evaluate(offset)
        if candidate is None:
            continue
        strike, delta, theta = candidate
        if not enforce_cap or abs(delta) <= target_delta:
            candidates.append((abs(target_delta - abs(delta)), strike, delta, theta))
    if not candidates:
        raise ValueError(f"Could not find a {right} strike at or below delta {target_delta}")
    _, strike, delta, theta = min(candidates)
    return strike, delta, theta


def option_value(leg: Leg, spot: float, day: date, volatility: float, args: argparse.Namespace) -> tuple[float, float, float]:
    years = max((leg.expiry - day).days, 1) / 365.0
    return bs_values(spot, leg.strike, years, volatility, args.risk_free_rate, leg.right)


def trade_leg(trades: list[Trade], day: date, action: str, leg: Leg,
              spot: float, volatility: float, args: argparse.Namespace,
              opening: bool, note: str, total_delta: float | None = None) -> float:
    price, delta, _ = option_value(leg, spot, day, volatility, args)
    contracts = abs(leg.quantity)
    # Short opening = credit; buying back a short = debit.
    cash_flow = price * contracts * args.multiplier * (1 if opening else -1)
    signed_delta = delta * (-1 if leg.quantity < 0 else 1)
    trades.append(Trade(day, action, leg.right, leg.expiry, leg.strike, signed_delta, price, spot, cash_flow, note, total_delta))
    return cash_flow


def total_short_delta(legs: dict[str, Leg], spot: float, day: date, volatility: float, args: argparse.Namespace) -> dict[str, tuple[float, float, float]]:
    return {right: option_value(leg, spot, day, volatility, args) for right, leg in legs.items()}


def combo_delta(legs: dict[str, Leg], spot: float, day: date,
                volatility: float, args: argparse.Namespace) -> float:
    """Return the signed delta of the currently open short-option combo."""
    return sum(option_value(leg, spot, day, volatility, args)[1] * leg.quantity
               for leg in legs.values())


def close_all(trades: list[Trade], legs: dict[str, Leg], day: date, spot: float,
             volatility: float, args: argparse.Namespace, note: str,
             action: str = "EXIT") -> float:
    cash = 0.0
    remaining = dict(legs)
    for right in list(remaining):
        leg = remaining.pop(right)
        cash += trade_leg(
            trades, day, action, leg, spot, volatility, args, False, note,
            combo_delta(remaining, spot, day, volatility, args),
        )
    return cash


def format_money(value: float) -> str:
    return f"{value:,.2f}"


def active_day_summary(trades: list[Trade], limit: int = 10) -> list[tuple[date, int, dict[str, int]]]:
    """Return the busiest days by non-exit ledger action rows."""
    by_day: dict[date, Counter[str]] = defaultdict(Counter)
    for trade in trades:
        if trade.action in {"EXIT", "HEDGE_EXIT"}:
            continue
        by_day[trade.day][trade.action] += 1
    ranked = sorted(
        ((day, sum(counts.values()), dict(counts)) for day, counts in by_day.items()),
        key=lambda item: (-item[1], item[0]),
    )
    return ranked[:limit]


def run_backtest(bars: list[Bar], args: argparse.Namespace, *, warmup: Sequence[Bar] = ()) -> tuple[list[Trade], float, list[str]]:
    trades: list[Trade] = []
    messages: list[str] = []
    cash = 0.0
    legs: dict[str, Leg] = {}
    expiry = None
    history = list(warmup)

    # Reserve the terminal bar for closing the remaining position.  This
    # prevents a final-day roll/reposition from creating an artificial open
    # trade with no subsequent holding period.
    for bar in bars[:-1]:
        history.append(bar)
        vol = realized_vol(history, args.vol_window)
        baseline = realized_vol(history, args.vol_baseline_window)
        if vol is None:
            continue
        baseline = baseline or vol

        if not legs:
            expiry = next_monthly_expiry(bar.day + timedelta(days=args.entry_dte))
            try:
                put_strike, _, _ = choose_strike(bar.close, expiry, bar.day, vol, args.entry_delta, "P", args, enforce_cap=False)
                call_strike, _, _ = choose_strike(bar.close, expiry, bar.day, vol, args.entry_delta, "C", args, enforce_cap=False)
            except ValueError as exc:
                messages.append(f"{bar.day} SKIP entry: {exc}; trying the next available bar")
                continue
            legs = {
                "P": Leg("P", put_strike, expiry),
                "C": Leg("C", call_strike, expiry),
            }
            entry_values = total_short_delta(legs, bar.close, bar.day, vol, args)
            current_combo_delta = 0.0
            for leg in legs.values():
                current_combo_delta += entry_values[leg.right][1] * leg.quantity
                cash += trade_leg(trades, bar.day, "ENTRY", leg, bar.close, vol, args, True, f"new monthly strangle; target {args.entry_dte} DTE", current_combo_delta)
            actual_dte = (expiry - bar.day).days
            messages.append(f"{bar.day} ENTRY spot {bar.close:.2f}, monthly expiry {expiry}, {actual_dte} DTE (target {args.entry_dte}), vol {vol:.3f}, combo delta {current_combo_delta:.3f}, strikes P{put_strike:g}/C{call_strike:g}")
            continue

        values = total_short_delta(legs, bar.close, bar.day, vol, args)
        current_combo_delta = (
            values["P"][1] * legs["P"].quantity
            + values["C"][1] * legs["C"].quantity
        )
        dte = min((leg.expiry - bar.day).days for leg in legs.values())

        if dte <= 0:
            action = "ROLL"
            reason = "synthetic expiration reached; roll both legs into the same new expiration"
            replacement_rights = ("P", "C")
        else:
            rule_result = classify_position(
                dte=dte,
                put_delta=values["P"][1],
                call_delta=values["C"][1],
                spot=bar.close,
                put_strike=legs["P"].strike,
                call_strike=legs["C"].strike,
                put_iv=vol,
                call_iv=vol,
                historical_vol=baseline,
                vol_spike_ratio=args.vol_spike_ratio,
                alert_delta=args.alert_delta,
                threat_delta=args.threat_delta,
                close_review_delta=args.close_review_delta,
            )
            action = rule_result.action
            reason = "; ".join(rule_result.reasons)
            replacement_rights = rule_result.replacement_rights

        if action == "TEMPORARY_CLOSE_REVIEW":
            note = f"temporary close after review trigger: {reason}"
            cash += close_all(
                trades, legs, bar.day, bar.close, vol, args, note, action="CLOSE",
            )
            legs.clear()
            expiry = None
            messages.append(
                f"{bar.day} CLOSE both legs at spot {bar.close:.2f}, "
                f"combo delta {current_combo_delta:.3f}; realized PnL recorded: {reason}"
            )
            continue
        if action not in {"ROLL", "REPOSITION"}:
            continue

        if action == "ROLL":
            target_day = bar.day + timedelta(days=args.entry_dte)
            latest_expiry = max(leg.expiry for leg in legs.values())
            new_expiry = next_monthly_expiry(max(target_day, latest_expiry + timedelta(days=1)))
            rights = list(replacement_rights)
            try:
                new_strikes = {
                    right: choose_strike(
                        bar.close, new_expiry, bar.day, vol,
                        shared_rules.LOW_DELTA_REPLACEMENT_TARGET
                        if abs(values[right][1]) < shared_rules.SINGLE_LEG_KEEP_DELTA_MIN
                        else args.replacement_delta,
                        right, args,
                    )[0]
                    for right in rights
                }
            except ValueError as exc:
                messages.append(f"{bar.day} SKIP ROLL: {exc}; keeping the current position")
                continue
            for right in rights:
                old_leg = legs.pop(right)
                cash += trade_leg(
                    trades, bar.day, action, old_leg, bar.close, vol, args,
                    False, f"close old {right}; {reason}",
                    combo_delta(legs, bar.close, bar.day, vol, args),
                )
            for right in rights:
                new_leg = Leg(right, new_strikes[right], new_expiry)
                legs[right] = new_leg
                cash += trade_leg(
                    trades, bar.day, action, new_leg, bar.close, vol, args,
                    True, "open new expiry",
                    combo_delta(legs, bar.close, bar.day, vol, args),
                )
            expiry = min(leg.expiry for leg in legs.values())
        else:
            rights = list(replacement_rights)
            for right in rights:
                try:
                    leg_expiry = legs[right].expiry
                    target_delta = (
                        shared_rules.LOW_DELTA_REPLACEMENT_TARGET
                        if abs(values[right][1]) < shared_rules.SINGLE_LEG_KEEP_DELTA_MIN
                        else args.replacement_delta
                    )
                    new_strike, _, _ = choose_strike(bar.close, leg_expiry, bar.day, vol, target_delta, right, args)
                except ValueError as exc:
                    messages.append(f"{bar.day} SKIP {action} {right}: {exc}; keeping the leg unchanged")
                    continue
                old_leg = legs.pop(right)
                cash += trade_leg(
                    trades, bar.day, action, old_leg, bar.close, vol, args,
                    False, f"close old {right}; {reason}",
                    combo_delta(legs, bar.close, bar.day, vol, args),
                )
                new_leg = Leg(right, new_strike, leg_expiry)
                legs[right] = new_leg
                cash += trade_leg(
                    trades, bar.day, action, new_leg, bar.close, vol, args,
                    True, f"open replacement {right}",
                    combo_delta(legs, bar.close, bar.day, vol, args),
                )
        messages.append(f"{bar.day} {action} spot {bar.close:.2f}: {reason}")

    if legs:
        final = bars[-1]
        vol = realized_vol([*history, final], args.vol_window) or 0.30
        cash += close_all(trades, legs, final.day, final.close, vol, args, "end of backtest")
    return trades, cash, messages


def marked_pnl_curve(bars: list[Bar], trades: list[Trade], args: argparse.Namespace, *, warmup: Sequence[Bar] = ()) -> list[float]:
    """Mark open options and hedges daily, adding realized PnL for closed trades."""
    events_by_day: dict[date, list[Trade]] = defaultdict(list)
    for trade in trades:
        events_by_day[trade.day].append(trade)

    positions: dict[str, tuple[Leg, float]] = {}
    hedge_shares = 0
    hedge_open_cash_flow = 0.0
    realized_pnl = 0.0
    history = list(warmup)
    curve: list[float] = []

    for bar in bars:
        history.append(bar)
        volatility = realized_vol(history, args.vol_window) or 0.30
        for trade in events_by_day.get(bar.day, []):
            if trade.action == "HEDGE":
                hedge_shares = round(-trade.cash_flow / trade.spot)
                hedge_open_cash_flow = trade.cash_flow
                continue
            if trade.action == "HEDGE_EXIT":
                realized_pnl += hedge_open_cash_flow + trade.cash_flow
                hedge_shares = 0
                hedge_open_cash_flow = 0.0
                continue
            if trade.leg not in {"P", "C"}:
                continue

            opening = trade.action == "ENTRY" or trade.note.lower().startswith("open ")
            if opening:
                if trade.expiry is None or trade.strike is None:
                    continue
                positions[trade.leg] = (Leg(trade.leg, trade.strike, trade.expiry), trade.cash_flow)
            else:
                open_position = positions.pop(trade.leg, None)
                if open_position is not None:
                    realized_pnl += open_position[1] + trade.cash_flow

        unrealized_options = 0.0
        for leg, opening_cash_flow in positions.values():
            price, _, _ = option_value(leg, bar.close, bar.day, volatility, args)
            unrealized_options += opening_cash_flow - price * abs(leg.quantity) * args.multiplier
        unrealized_hedge = hedge_open_cash_flow + hedge_shares * bar.close
        curve.append(realized_pnl + unrealized_options + unrealized_hedge)

    return curve


def max_drawdown(curve: list[float]) -> float:
    peak = 0.0
    drawdown = 0.0
    for value in curve:
        peak = max(peak, value)
        drawdown = max(drawdown, peak - value)
    return drawdown


def summarize_results(
    bars: list[Bar], trades: list[Trade], pnl: float, args: argparse.Namespace, cost_per_trade: float,
    *, warmup: Sequence[Bar] = (),
) -> dict[str, float | int]:
    drawdown = max_drawdown(marked_pnl_curve(bars, trades, args, warmup=warmup))
    trade_cost = len(trades) * cost_per_trade
    net_pnl = pnl - trade_cost
    return {
        "total_pnl": pnl,
        "net_pnl": net_pnl,
        "max_drawdown": drawdown,
        "score": net_pnl - drawdown,
        "trades": len(trades),
        "trade_cost": trade_cost,
    }


def print_report(trades: list[Trade], pnl: float, messages: list[str], bars: list[Bar], args: argparse.Namespace,
                 *, warmup: Sequence[Bar] = (), all_bars: Sequence[Bar] = ()) -> None:
    print(f"Backtest period: {bars[0].day} to {bars[-1].day} ({len(bars)} daily bars)")
    print(f"Ruleset: {args.ruleset}")
    if all_bars:
        print(f"Input CSV: {args.csv} ({all_bars[0].day} to {all_bars[-1].day}, {len(all_bars)} daily bars)")
    fit = getattr(args, "optimization_result", {})
    if fitted_csv := fit.get("dataset"):
        print(f"Fitted on: {fitted_csv}")
        if fit.get("start") and fit.get("end"):
            print(f"Fitted window: {fit['start']} to {fit['end']}")
        else:
            print("Fitted window: full CSV (older fit)")
        if args.csv.name != fitted_csv:
            print("Dataset comparison: cross-dataset backtest. The optimizer used a different CSV.")
    print("Approximation: daily closes + Black-Scholes prices using rolling realized volatility; no historical option quotes.")
    if warmup:
        print(f"Volatility warm-up: {len(warmup)} daily bars before the backtest period")
    print(f"Entry DTE target: {args.entry_dte}; entry delta: {args.entry_delta:.2f}; replacement delta: {args.replacement_delta:.2f}; alert delta: {args.alert_delta:.2f}; long-DTE reposition delta: {args.threat_delta:.2f}")
    print("Expiry selection: standard monthly expirations only (third Friday, shifted to Thursday when the market is closed). Entry/roll DTE is a target; the first monthly expiry on or after it is used.")
    print(f"Long-DTE reposition: DTE > {shared_rules.LONG_REPOSITION_MIN_DTE} and a threatened short-leg delta >= {args.threat_delta:.2f}; no upper-DTE limit.")
    risk_roll_delta = shared_rules.PARAMETERS.get("risk_roll_delta")
    if risk_roll_delta is not None:
        print(f"Risk roll: either leg at |delta| >= {risk_roll_delta:.2f} triggers a roll of both legs to a later monthly expiry, subject to temporary-close precedence.")
    print(f"Roll: replace both legs into the same new expiry. Reposition: keep the untested leg when |delta| >= {shared_rules.SINGLE_LEG_KEEP_DELTA_MIN:.2f}; if below, adjust it toward {shared_rules.LOW_DELTA_REPLACEMENT_TARGET:.2f}")
    print("Stock hedges are unavailable in this OHLC backtest because it lacks opening option spreads and account excess liquidity.")
    print(f"Temporary close: delta >= {args.close_review_delta:.2f} and either a strike breach or rolling realized volatility >= baseline x {args.vol_spike_ratio:.2f}; close both legs at that bar's close, realize PnL, then allow entry on the next eligible bar.")
    print("\nTRADES")
    columns = ("Date", "Action", "Qty", "Leg", "Expiry", "Strike", "Delta", "TDelta", "Price", "Spot", "CashFlow", "PnL")
    rows = []
    running_pnl = 0.0
    for trade in trades:
        expiry = trade.expiry.isoformat() if trade.expiry else "-"
        strike = f"{trade.strike:.2f}" if trade.strike is not None else "-"
        delta = f"{trade.delta:.3f}" if trade.delta is not None else "-"
        price = f"{trade.price:.3f}" if trade.price is not None else "-"
        total_delta = f"{trade.total_delta:.3f}" if trade.total_delta is not None else "-"
        running_pnl += trade.cash_flow
        opening = trade.action in {"ENTRY", "HEDGE"} or trade.note.startswith("open")
        if trade.action in {"HEDGE", "HEDGE_EXIT"}:
            quantity = round(-trade.cash_flow / trade.spot)
        else:
            quantity = -1 if opening else 1
        rows.append((
            str(trade.day), trade.action, f"{quantity:+d}", trade.leg, expiry, strike, delta,
            total_delta, price, f"{trade.spot:.2f}", f"{trade.cash_flow:.2f}",
            f"{running_pnl:.2f}" if not opening else "", trade.note,
        ))
    widths = [max(map(len, column)) for column in zip(columns, *rows)]
    print(" | ".join(label.ljust(width) for label, width in zip(columns, widths)) + " | Note")
    print("-+-".join("-" * width for width in widths) + "-+-----")
    for row in rows:
        rendered = " | ".join(
            value.ljust(width) if label in {"Date", "Action", "Leg", "Expiry"} else value.rjust(width)
            for label, width, value in zip(columns, widths, row)
        )
        print(rendered + " | " + row[-1])
    print("\nSUMMARY")
    cost_per_trade = getattr(args, "cost_per_trade", 0.0)
    metrics = summarize_results(bars, trades, pnl, args, cost_per_trade, warmup=warmup)
    print(f"Gross P&L: {format_money(metrics['total_pnl'])}")
    print(f"Estimated costs: {format_money(metrics['trade_cost'])} ({format_money(cost_per_trade)} per trade row)")
    print(f"Net P&L: {format_money(metrics['net_pnl'])}")
    print(f"Gross Max Drawdown: {format_money(metrics['max_drawdown'])}")
    print(f"Selection score: {format_money(metrics['score'])} (net P&L - gross max drawdown)")
    print(f"Trade cash-flow rows: {len(trades)}")
    busiest = active_day_summary(trades)
    print("\nMOST ACTIVE DAYS (non-exit ledger action rows)")
    if not busiest:
        print("  None")
    else:
        for day, count, breakdown in busiest:
            details = ", ".join(f"{action}={number}" for action, number in sorted(breakdown.items()))
            print(f"  {day}: {count} action rows ({details})")


def main() -> int:
    args = parse_args()
    all_bars = read_bars(args.csv)
    bars = select_period(all_bars, args)
    warmup = volatility_warmup(all_bars, bars, args)
    trades, pnl, messages = run_backtest(bars, args, warmup=warmup)
    print_report(trades, pnl, messages, bars, args, warmup=warmup, all_bars=all_bars)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
