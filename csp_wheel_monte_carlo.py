#!/usr/bin/env python3
"""Search for CSP wheel rules using the Pine-based daily backtest."""

from __future__ import annotations

import argparse
import json
import random
import re
from dataclasses import asdict, replace
from pathlib import Path

from csp_wheel_backtest import (
    COMMISSION_PER_TRADE, DEFAULT_RULESET_PATH, MAX_ROLL_DTE, Backtest, Rules,
    add_backtest_arguments, load_rules, read_bars,
    realized_volatility_series, run_backtest,
)


def search_bounds(rules: Rules, warmup_bars: int) -> dict[str, tuple[int, int, int]]:
    bounds = {
        "target_delta": (5, 90, 5),
        "roll_delta": (6, 99, 5),
        "rv_days": (5, min(max(60, rules.rv_days), warmup_bars - 20), 4),
        "regime_days": (20, min(max(126, rules.regime_days), warmup_bars - 5), 9),
        "regime_percentile": (1, 99, 8),
        "entry_dte": (20, 40, 4),
        "entry_spacing": (1, max(60, rules.entry_spacing), 4),
    }
    if rules.enable_rolls:
        bounds["roll_dte"] = (21, MAX_ROLL_DTE, 14)
    return bounds


def candidate_rules(
    rules: Rules, rng: random.Random, bounds: dict[str, tuple[int, int, int]],
    warmup_bars: int, radius_scale: int | None,
) -> Rules:
    if radius_scale is None:
        names = bounds
    else:
        names = rng.sample(tuple(bounds), rng.randint(1, 3 if radius_scale == 1 else 5))
    changes = {}
    for name in names:
        minimum, maximum, radius = bounds[name]
        current = getattr(rules, name)
        if name.endswith("_delta"):
            current = round(current * 100)
        if radius_scale is not None:
            radius *= radius_scale
            minimum, maximum = max(minimum, current - radius), min(maximum, current + radius)
        value = rng.randint(minimum, maximum)
        changes[name] = value / 100 if name.endswith("_delta") else value
    target = changes.get("target_delta", rules.target_delta)
    threshold = changes.get("roll_delta", rules.roll_delta)
    if target >= threshold:
        changes["target_delta"] = max(0.05, min(0.90, round(threshold - 0.01, 2)))
    rv_days = changes.get("rv_days", rules.rv_days)
    if rv_days + changes.get("regime_days", rules.regime_days) > warmup_bars:
        changes["regime_days"] = warmup_bars - rv_days
    return replace(rules, **changes)


def rank(result: Backtest) -> tuple[float, float, int]:
    return result.pnl - result.max_drawdown, result.pnl, -len(result.events)


def trade_ledger(result: Backtest) -> tuple:
    return tuple((event.day, event.action, event.put, event.replacement) for event in result.events)


def progress_metrics(result: Backtest, gross_pnl: float) -> str:
    return (f"gross PnL {gross_pnl:,.2f}, net PnL {result.pnl:,.2f}, "
            f"net max drawdown {result.max_drawdown:,.2f}, trade rows {len(result.events):,}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_backtest_arguments(parser)
    parser.add_argument("iterations", type=int, help="Number of rulesets to evaluate, including the starting ruleset")
    parser.add_argument("--seed", type=int, default=1729, help="Random search seed (default: 1729)")
    parser.add_argument("--ticker", help="Ticker for the ruleset title (default: inferred from the CSV name)")
    parser.add_argument("--output", type=Path, help="Path for the winning ruleset JSON (default: beside the CSV)")
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("iterations must be at least 1")

    csv_path = args.csv.resolve()
    starting_path = args.ruleset.resolve() if args.ruleset else None
    output = args.output or csv_path.with_name(f"{csv_path.stem}_csp_best_rules.json")
    if args.output is None and output.resolve() == starting_path:
        output = csv_path.with_name(f"{csv_path.stem}_csp_refined_rules.json")
    if output.resolve() == starting_path:
        parser.error("Choose an output path different from the starting ruleset.")

    try:
        bars = read_bars(csv_path)
        base_rules = load_rules(starting_path)
        best_rules = base_rules
        realized_by_window = {base_rules.rv_days: realized_volatility_series(bars, base_rules.rv_days)}
        best = run_backtest(bars, base_rules, args.start, args.end, realized=realized_by_window[base_rules.rv_days])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    evaluation_start, evaluation_end = best.first_day, best.last_day
    warmup_bars = sum(bar.day < evaluation_start for bar in bars)
    bounds = search_bounds(base_rules, warmup_bars)
    rng = random.Random(args.seed)
    best_rank = rank(best)
    starting_score = best_rank[0]
    best_cost = sum(event.execution_cost(base_rules.half_spread) for event in best.events)
    best_gross = highest_gross = best.pnl + best_cost
    lowest_drawdown = best.max_drawdown
    seen = {base_rules}
    starting_ledger = trade_ledger(best)
    distinct_ledgers = {starting_ledger}
    elite = {starting_ledger: (best_rank, base_rules)}
    print(f"Starting ruleset: {starting_path or DEFAULT_RULESET_PATH}")
    print(f"Modeled costs: ${COMMISSION_PER_TRADE:.2f} commission per sell or roll, "
          f"{base_rules.half_spread:.2f} half-spread per share per option leg")
    print(f"Search seed: {args.seed}. Mixing local changes, wider mutations, and broad restarts.")
    print(f"Evaluation 1/{args.iterations} (starting ruleset): {progress_metrics(best, best_gross)}, "
          f"score {starting_score:,.2f}", flush=True)
    for iteration in range(2, args.iterations + 1):
        mode = iteration % 4
        for _ in range(300):
            if mode == 0:
                parent, radius = base_rules, None
            elif mode == 1:
                parent, radius = best_rules, 1
            else:
                _, parent = rng.choice(tuple(elite.values()))
                radius = 1 if mode == 2 else 3
            candidate = candidate_rules(parent, rng, bounds, warmup_bars, radius)
            if candidate not in seen:
                break
        else:
            parser.error("Could not find another distinct candidate. Try fewer evaluations.")
        seen.add(candidate)
        if candidate.rv_days not in realized_by_window:
            realized_by_window[candidate.rv_days] = realized_volatility_series(bars, candidate.rv_days)
        result = run_backtest(bars, candidate, evaluation_start, evaluation_end,
                              realized=realized_by_window[candidate.rv_days])
        candidate_rank = rank(result)
        cost = sum(event.execution_cost(candidate.half_spread) for event in result.events)
        gross_pnl = result.pnl + cost
        highest_gross = max(highest_gross, gross_pnl)
        lowest_drawdown = min(lowest_drawdown, result.max_drawdown)
        ledger = trade_ledger(result)
        distinct_ledgers.add(ledger)
        if ledger not in elite or candidate_rank > elite[ledger][0]:
            elite[ledger] = (candidate_rank, candidate)
            if len(elite) > 16:
                del elite[min(elite, key=lambda key: elite[key][0])]
        if candidate_rank > best_rank:
            best_rules, best, best_rank = candidate, result, candidate_rank
            best_cost, best_gross = cost, gross_pnl
        if iteration % max(1, args.iterations // 10) == 0 or iteration == args.iterations:
            print(f"Evaluation {iteration}/{args.iterations}: best score {best_rank[0]:,.2f} "
                  f"({progress_metrics(best, best_gross)}); {len(distinct_ledgers):,} distinct trade ledgers",
                  flush=True)

    ticker = (args.ticker or "").strip() or re.sub(r"_\d+[mhdw]$", "", args.csv.stem, flags=re.IGNORECASE)
    ruleset = {
        "schema_version": 1,
        "strategy": "csp_wheel",
        "name": f"{ticker.upper()} CSP Wheel",
        "parameters": asdict(best_rules),
        "optimization_result": {
            "dataset": csv_path.name,
            "start": best.first_day.isoformat(),
            "end": best.last_day.isoformat(),
            "evaluations": len(seen),
            "distinct_trade_ledgers": len(distinct_ledgers),
            "seed": args.seed,
            "objective": "maximize net marked P&L minus net maximum daily-close drawdown",
            "starting_score": round(starting_score, 2),
            "pnl": round(best.pnl, 2),
            "gross_pnl": round(best_gross, 2),
            "estimated_trade_cost": round(best_cost, 2),
            "max_drawdown": round(best.max_drawdown, 2),
            "score": round(best_rank[0], 2),
            "events": len(best.events),
        },
    }
    try:
        output.write_text(json.dumps(ruleset, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    print("\nBEST RULESET")
    print(f"Gross PnL:       {best_gross:,.2f}")
    print(f"Estimated costs: {best_cost:,.2f}")
    print(f"Net PnL:         {best.pnl:,.2f}")
    print(f"Net max drawdown: {best.max_drawdown:,.2f}")
    print(f"Selection score: {best_rank[0]:,.2f}  (net PnL - net max drawdown)")
    print(f"Trade rows:      {len(best.events):,}")
    print(f"Distinct trade ledgers: {len(distinct_ledgers):,} of {args.iterations:,} evaluations")
    print(f"Best gross PnL:  {highest_gross:,.2f}")
    print(f"Lowest drawdown: {lowest_drawdown:,.2f}")
    print(f"Ruleset saved:   {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
