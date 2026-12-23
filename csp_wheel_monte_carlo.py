#!/usr/bin/env python3
"""Search for CSP wheel rules using the Pine-based daily backtest."""

from __future__ import annotations

import argparse
import json
import random
import re
from dataclasses import asdict, replace
from pathlib import Path

from csp_wheel_backtest import Rules, add_backtest_arguments, load_rules, read_bars, run_backtest


def candidate_rules(rules: Rules, rng: random.Random, broad: bool) -> Rules:
    bounds = {
        "target_delta": (5, 90, 5),
        "regime_percentile": (1, 99, 8),
        "entry_dte": (20, 40, 4),
        "entry_spacing": (1, max(20, rules.entry_spacing), 2),
    }
    if rules.enable_rolls:
        bounds.update(roll_delta=(6, 99, 5), roll_dte=(21, 120, 7))
    changes = {}
    for name in rng.sample(tuple(bounds), len(bounds) if broad else rng.randint(1, 3)):
        minimum, maximum, radius = bounds[name]
        current = getattr(rules, name)
        if name.endswith("_delta"):
            current = round(current * 100)
        if not broad:
            minimum, maximum = max(minimum, current - radius), min(maximum, current + radius)
        value = rng.randint(minimum, maximum)
        changes[name] = value / 100 if name.endswith("_delta") else value
    target = changes.get("target_delta", rules.target_delta)
    threshold = changes.get("roll_delta", rules.roll_delta)
    if target >= threshold:
        changes["target_delta"] = max(0.05, min(0.90, round(threshold - 0.01, 2)))
    return replace(rules, **changes)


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
        best = run_backtest(bars, base_rules, args.start, args.end)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    def rank(result):
        return result.pnl - result.max_drawdown, result.pnl, -len(result.events)

    rng = random.Random(args.seed)
    best_rank = rank(best)
    seen = {base_rules}
    print(f"Evaluation 1/{args.iterations} | Starting score {best_rank[0]:,.2f}")
    for iteration in range(2, args.iterations + 1):
        for _ in range(300):
            broad = iteration % 5 == 0
            candidate = candidate_rules(base_rules if broad else best_rules, rng, broad)
            if candidate not in seen:
                break
        else:
            parser.error("Could not find another distinct candidate. Try fewer evaluations.")
        seen.add(candidate)
        result = run_backtest(bars, candidate, args.start, args.end)
        if rank(result) > best_rank:
            best_rules, best, best_rank = candidate, result, rank(result)
        if iteration % max(1, args.iterations // 10) == 0 or iteration == args.iterations:
            print(f"Evaluation {iteration}/{args.iterations} | Best score {best_rank[0]:,.2f}")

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
            "seed": args.seed,
            "objective": "maximize marked P&L after modeled trading costs minus maximum drawdown",
            "pnl": round(best.pnl, 2),
            "max_drawdown": round(best.max_drawdown, 2),
            "score": round(best_rank[0], 2),
            "events": len(best.events),
        },
    }
    try:
        output.write_text(json.dumps(ruleset, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    print(f"Marked P&L {best.pnl:,.2f} | Max drawdown {best.max_drawdown:,.2f}")
    print(f"Ruleset saved to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
