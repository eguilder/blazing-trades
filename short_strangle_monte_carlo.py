#!/usr/bin/env python3
"""Adaptive Monte Carlo search for short-strangle strategy rules.

Usage: python short_strangle_monte_carlo.py OHLC.csv ITERATIONS --ruleset RULES.json

The selection score subtracts estimated execution costs and maximum daily-close
drawdown from gross PnL. Each trade ledger row counts as one fill.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import random
import tempfile
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import short_strangle_backtest as backtest
import short_strangle_rules as shared_rules

DEFAULT_COST_PER_TRADE = 100.0


FLOAT_BOUNDS = {
    "entry_delta": (0.15, 0.35),
    "replacement_delta": (0.10, 0.30),
    "alert_delta": (0.18, 0.40),
    "threat_delta": (0.25, 0.55),
    "close_review_delta": (0.35, 0.65),
    "hedge_max_call_delta": (0.28, 0.55),
    "hedge_min_untested_delta": (0.10, 0.30),
    "hedge_max_untested_delta": (0.25, 0.50),
    "vol_spike_ratio": (0.95, 2.00),
    "low_delta_trigger": (0.05, 0.18),
    "low_delta_replace_below": (0.12, 0.30),
    "single_leg_keep_delta_min": (0.08, 0.25),
    "low_delta_replacement_target": (0.15, 0.35),
}

INTEGER_BOUNDS = {
    "entry_dte": (35, 60),
    "roll_dte": (10, 28),
    "early_reposition_max_dte": (21, 33),
    "hedge_max_hold_days": (1, 5),
    "vol_window": (20, 45),
}

FLOAT_STEPS = {
    "entry_delta": 0.025,
    "replacement_delta": 0.025,
    "alert_delta": 0.025,
    "threat_delta": 0.03,
    "close_review_delta": 0.03,
    "hedge_max_call_delta": 0.03,
    "hedge_min_untested_delta": 0.025,
    "hedge_max_untested_delta": 0.03,
    "vol_spike_ratio": 0.12,
    "low_delta_trigger": 0.02,
    "low_delta_replace_below": 0.025,
    "single_leg_keep_delta_min": 0.02,
    "low_delta_replacement_target": 0.025,
}

INTEGER_STEPS = {
    "entry_dte": 4,
    "roll_dte": 2,
    "early_reposition_max_dte": 2,
    "hedge_max_hold_days": 1,
    "vol_window": 4,
    "vol_baseline_window": 8,
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Search nearby short-strangle rulesets against a daily OHLC dataset."
    )
    parser.add_argument("csv", type=Path, help="Daily OHLC CSV from ibkr_historical.py")
    parser.add_argument("iterations", type=int, help="Number of rulesets to evaluate, including the starting ruleset")
    parser.add_argument("--ruleset", type=Path, required=True, help="Starting strategy ruleset JSON")
    parser.add_argument(
        "--cost-per-trade", type=float, default=DEFAULT_COST_PER_TRADE,
        help="Estimated cost per ledger fill in PnL currency units (default: %(default)g)",
    )
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("iterations must be at least 1")
    if not math.isfinite(args.cost_per_trade) or args.cost_per_trade < 0:
        parser.error("--cost-per-trade must be finite and nonnegative")
    return args


def clamp(value: float, bounds: tuple[float, float]) -> float:
    return min(bounds[1], max(bounds[0], value))


def align_reposition_windows(parameters: dict) -> None:
    """Cover every DTE above the roll cutoff with adjacent reposition windows."""
    early_start = int(parameters["roll_dte"]) + 1
    early_end = max(early_start, int(parameters["early_reposition_max_dte"]))
    parameters["early_reposition_min_dte"] = early_start
    parameters["early_reposition_max_dte"] = early_end
    # Early includes its upper bound. The shared long rule applies strictly above it.
    parameters["long_reposition_min_dte"] = early_end


def normalize_parameters(parameters: dict, bar_count: int) -> dict:
    """Round candidates and keep related rule thresholds logically ordered."""
    result = copy.deepcopy(parameters)
    for key, bounds in FLOAT_BOUNDS.items():
        result[key] = round(clamp(float(result[key]), bounds), 2)

    for key, bounds in INTEGER_BOUNDS.items():
        result[key] = int(round(clamp(float(result[key]), bounds)))

    max_window = max(20, min(45, bar_count - 7))
    result["vol_window"] = int(clamp(result["vol_window"], (20, max_window)))
    max_baseline = bar_count - 2
    result["vol_baseline_window"] = int(clamp(
        result["vol_baseline_window"],
        (result["vol_window"] + 5, max_baseline),
    ))

    align_reposition_windows(result)

    result["threat_delta"] = round(max(result["threat_delta"], result["alert_delta"] + 0.02), 2)
    result["close_review_delta"] = round(max(result["close_review_delta"], result["alert_delta"] + 0.05), 2)
    result["hedge_max_call_delta"] = round(max(result["hedge_max_call_delta"], result["alert_delta"] + 0.02), 2)

    hedge_min = result["hedge_min_untested_delta"]
    hedge_max = result["hedge_max_untested_delta"]
    result["hedge_min_untested_delta"], result["hedge_max_untested_delta"] = sorted((hedge_min, hedge_max))
    result["low_delta_replace_below"] = round(max(
        result["low_delta_replace_below"], result["low_delta_trigger"] + 0.02,
    ), 2)
    result["low_delta_replacement_target"] = round(max(
        result["low_delta_replacement_target"], result["single_leg_keep_delta_min"] + 0.02,
    ), 2)
    return result


def fingerprint(parameters: dict) -> tuple:
    return tuple(sorted(parameters.items()))


def random_value(rng: random.Random, key: str, bounds: tuple[float, float]) -> float | int:
    value = rng.uniform(*bounds)
    return int(round(value)) if key in INTEGER_STEPS else round(value, 2)


def mutate(
    parent: dict,
    rng: random.Random,
    radius: float,
    bar_count: int,
    broad_jump: bool,
) -> dict:
    candidate = copy.deepcopy(parent)
    keys = list(FLOAT_BOUNDS) + list(INTEGER_BOUNDS) + ["vol_baseline_window"]

    if broad_jump:
        changed = rng.sample(keys, rng.randint(4, min(9, len(keys))))
        for key in changed:
            bounds = (
                FLOAT_BOUNDS.get(key)
                or INTEGER_BOUNDS.get(key)
                or (max(25, candidate["vol_window"] + 5), bar_count - 2)
            )
            candidate[key] = random_value(rng, key, bounds)
    else:
        count = rng.choices((1, 2, 3, 4, 5), weights=(30, 30, 22, 13, 5), k=1)[0]
        for key in rng.sample(keys, count):
            if key in FLOAT_BOUNDS:
                low, high = FLOAT_BOUNDS[key]
                candidate[key] += rng.gauss(0.0, FLOAT_STEPS[key] * radius)
                candidate[key] = round(min(high, max(low, candidate[key])), 2)
            else:
                low, high = INTEGER_BOUNDS.get(key, (25, bar_count - 2))
                step = INTEGER_STEPS[key]
                candidate[key] += rng.randint(-max(1, round(step * radius)), max(1, round(step * radius)))
                candidate[key] = int(min(high, max(low, candidate[key])))

    return normalize_parameters(candidate, bar_count)


def build_args(csv_path: Path, ruleset_path: Path, parameters: dict) -> SimpleNamespace:
    return SimpleNamespace(
        csv=csv_path,
        ruleset=ruleset_path,
        start=None,
        end=None,
        entry_dte=int(parameters["entry_dte"]),
        entry_delta=float(parameters["entry_delta"]),
        alert_delta=float(parameters["alert_delta"]),
        threat_delta=float(parameters["threat_delta"]),
        close_review_delta=float(parameters["close_review_delta"]),
        replacement_delta=float(parameters["replacement_delta"]),
        risk_free_rate=0.05,
        vol_window=int(parameters["vol_window"]),
        vol_baseline_window=int(parameters["vol_baseline_window"]),
        vol_spike_ratio=float(parameters["vol_spike_ratio"]),
        hedge_max_call_delta=float(parameters["hedge_max_call_delta"]),
        strike_step=5.0,
        multiplier=int(parameters["contract_multiplier"]),
        shares_per_contract=int(parameters["shares_per_contract"]),
    )


def marked_pnl_curve(bars: list[backtest.Bar], trades: list[backtest.Trade], args: SimpleNamespace) -> list[float]:
    """Mark open options and hedges daily, adding realized PnL for closed trades."""
    events_by_day: dict = defaultdict(list)
    for trade in trades:
        events_by_day[trade.day].append(trade)

    positions: dict[str, tuple[backtest.Leg, float]] = {}
    hedge_shares = 0
    hedge_open_cash_flow = 0.0
    realized_pnl = 0.0
    history: list[backtest.Bar] = []
    curve: list[float] = []

    for bar in bars:
        history.append(bar)
        volatility = backtest.realized_vol(history, args.vol_window) or 0.30
        for trade in events_by_day.get(bar.day, ()):
            if trade.action == "HEDGE":
                hedge_shares = int(round(-trade.cash_flow / trade.spot))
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
                positions[trade.leg] = (
                    backtest.Leg(trade.leg, trade.strike, trade.expiry),
                    trade.cash_flow,
                )
            else:
                open_position = positions.pop(trade.leg, None)
                if open_position is not None:
                    realized_pnl += open_position[1] + trade.cash_flow

        unrealized_options = 0.0
        for leg, opening_cash_flow in positions.values():
            price, _, _ = backtest.option_value(leg, bar.close, bar.day, volatility, args)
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


def evaluate(
    csv_path: Path,
    bars: list[backtest.Bar],
    parameters: dict,
    template: dict,
    temporary_ruleset: Path,
    cost_per_trade: float,
) -> dict:
    candidate_ruleset = {
        "schema_version": template["schema_version"],
        "name": template.get("name", "Short Strangle Strategy"),
        "parameters": copy.deepcopy(parameters),
    }
    temporary_ruleset.write_text(json.dumps(candidate_ruleset), encoding="utf-8")
    selected = backtest.activate_ruleset(temporary_ruleset)
    args = build_args(csv_path, temporary_ruleset, selected["parameters"])
    trades, total_pnl, _ = backtest.run_backtest(bars, args)
    curve = marked_pnl_curve(bars, trades, args)
    drawdown = max_drawdown(curve)
    trade_count = len(trades)
    trade_cost = trade_count * cost_per_trade
    net_pnl = total_pnl - trade_cost
    return {
        "total_pnl": total_pnl,
        "net_pnl": net_pnl,
        "max_drawdown": drawdown,
        "score": net_pnl - drawdown,
        "trades": trade_count,
        "trade_cost": trade_cost,
        "candidate": candidate_ruleset,
    }


def result_rank(result: dict) -> tuple[float, int]:
    return result["score"], -result["trades"]


def main() -> int:
    cli = parse_args()
    csv_path = cli.csv.expanduser().resolve()
    bars = backtest.read_bars(csv_path)
    starting_path = cli.ruleset.expanduser().resolve()
    base_ruleset = shared_rules.load_ruleset(starting_path)
    base_parameters = base_ruleset["parameters"]
    minimum_bars = max(27, base_parameters["vol_window"] + 2, base_parameters["vol_baseline_window"] + 2)
    if len(bars) < minimum_bars:
        raise SystemExit(f"The dataset needs at least {minimum_bars} daily bars for this search.")

    output_path = csv_path.with_name(f"{csv_path.stem}_best_rules.json")
    if output_path.resolve() == starting_path:
        output_path = csv_path.with_name(f"{csv_path.stem}_refined_rules.json")
    print(f"Starting ruleset: {starting_path}")
    print(f"Estimated cost per trade row: {cli.cost_per_trade:,.2f}")
    rng = random.Random(1729)

    best = None
    best_pnl_result = None
    lowest_drawdown_result = None
    elite: list[dict] = []
    seen = set()
    radius = 1.0
    stagnation = 0

    with tempfile.TemporaryDirectory(prefix="short_strangle_mc_") as temporary_directory:
        temporary_ruleset = Path(temporary_directory) / "candidate_rules.json"
        initial_parameters = base_parameters.copy()
        align_reposition_windows(initial_parameters)
        if initial_parameters != base_parameters:
            early_start = initial_parameters["early_reposition_min_dte"]
            early_end = initial_parameters["early_reposition_max_dte"]
            print(f"Aligned starting DTE windows: early {early_start}–{early_end}, long {early_end + 1}+.")
        seen.add(fingerprint(initial_parameters))
        best = evaluate(csv_path, bars, initial_parameters, base_ruleset, temporary_ruleset, cli.cost_per_trade)
        best["parameters"] = initial_parameters
        best_pnl_result = best
        lowest_drawdown_result = best
        elite.append(best)
        print(
            f"Evaluation 1/{cli.iterations} (starting ruleset): "
            f"PnL {best['total_pnl']:,.2f}, max drawdown {best['max_drawdown']:,.2f}, "
            f"trade rows {best['trades']}, score {best['score']:,.2f}"
        )

        for iteration in range(2, cli.iterations + 1):
            broad_jump = stagnation >= 35 and rng.random() < 0.30
            parent = best["parameters"]
            if len(elite) > 1 and rng.random() < 0.20:
                parent = rng.choice(elite[: min(5, len(elite))])["parameters"]

            for _ in range(300):
                candidate = mutate(parent, rng, radius, len(bars), broad_jump)
                key = fingerprint(candidate)
                if key not in seen:
                    seen.add(key)
                    break
            else:
                candidate = normalize_parameters(base_parameters, len(bars))
                key = fingerprint(candidate)
                if key in seen:
                    raise RuntimeError("Could not generate a new ruleset candidate.")
                seen.add(key)

            result = evaluate(csv_path, bars, candidate, base_ruleset, temporary_ruleset, cli.cost_per_trade)
            result["parameters"] = candidate
            if result["total_pnl"] > best_pnl_result["total_pnl"]:
                best_pnl_result = result
            if result["max_drawdown"] < lowest_drawdown_result["max_drawdown"]:
                lowest_drawdown_result = result

            if result_rank(result) > result_rank(best):
                best = result
                stagnation = 0
                radius = max(0.55, radius * 0.93)
                elite.append(result)
                elite.sort(key=result_rank, reverse=True)
                elite = elite[:5]
            else:
                stagnation += 1
                if stagnation % 15 == 0:
                    radius = min(2.5, radius * 1.25)

            report_every = max(1, cli.iterations // 10)
            if iteration % report_every == 0 or iteration == cli.iterations:
                print(
                    f"Evaluation {iteration}/{cli.iterations}: best score {best['score']:,.2f} "
                    f"(net PnL {best['net_pnl']:,.2f}, max drawdown {best['max_drawdown']:,.2f}, "
                    f"trade rows {best['trades']})"
                )

    output_ruleset = copy.deepcopy(best["candidate"])
    output_ruleset["name"] = f"{base_ruleset.get('name', 'Short Strangle Strategy')} - Optimized"
    output_ruleset["optimization_result"] = {
        "dataset": csv_path.name,
        "evaluations": cli.iterations,
        "starting_ruleset": starting_path.name,
        "objective": "maximize gross PnL minus estimated trade costs and gross maximum daily-close drawdown",
        "total_pnl": round(best["total_pnl"], 2),
        "net_pnl": round(best["net_pnl"], 2),
        "max_drawdown": round(best["max_drawdown"], 2),
        "score": round(best["score"], 2),
        "trade_rows": best["trades"],
        "cost_per_trade": cli.cost_per_trade,
        "estimated_trade_cost": round(best["trade_cost"], 2),
    }
    output_path.write_text(json.dumps(output_ruleset, indent=2) + "\n", encoding="utf-8")

    print("\nBEST RULESET")
    print(f"Gross PnL:       {best['total_pnl']:,.2f}")
    print(f"Estimated costs: {best['trade_cost']:,.2f}")
    print(f"Net PnL:         {best['net_pnl']:,.2f}")
    print(f"Gross max drawdown: {best['max_drawdown']:,.2f}")
    print(f"Selection score: {best['score']:,.2f}  (net PnL - gross max drawdown)")
    print(f"Trade rows:      {best['trades']}")
    print(f"Best gross PnL:  {best_pnl_result['total_pnl']:,.2f}")
    print(f"Lowest drawdown: {lowest_drawdown_result['max_drawdown']:,.2f}")
    print(f"Ruleset saved:   {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
