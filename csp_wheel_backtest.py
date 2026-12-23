#!/usr/bin/env python3
"""Backtest the cash-secured put and assignment rules from agq_csp_simulator.pine."""

from __future__ import annotations

import argparse
import csv
import json
import math
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from statistics import pstdev


SHARES_PER_CONTRACT = 100
COMMISSION_PER_TRADE = 0.50
MAX_ROLL_DTE = 240
DEFAULT_RULESET_PATH = Path(__file__).resolve().parent / "data" / "csp_wheel_rules.json"


@dataclass(frozen=True)
class Rules:
    lookback_days: int | None = None
    rv_days: int = 20
    regime_days: int = 63
    regime_percentile: int = 75
    fixed_iv: float | None = None
    iv_multiplier: float = 1.0
    risk_free_rate: float = 0.04
    strike_step: float = 0.50
    target_delta: float = 0.35
    roll_delta: float = 0.40
    entry_dte: int = 30
    roll_dte: int = 49
    tranche_size: int = 2
    entry_spacing: int = 5
    contract_limit: int = 20
    cash_limit: float = 0.0
    half_spread: float = 0.10
    enable_rolls: bool = True

    def __post_init__(self):
        for name, minimum, maximum in (
            ("lookback_days", 30, None), ("rv_days", 5, None), ("regime_days", 20, None),
            ("regime_percentile", 1, 99), ("entry_dte", 20, 40), ("roll_dte", 21, MAX_ROLL_DTE),
            ("tranche_size", 1, 20), ("entry_spacing", 1, None), ("contract_limit", 1, 20),
        ):
            value = getattr(self, name)
            if name == "lookback_days" and value is None:
                continue
            if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
                raise ValueError(f"Invalid whole-number CSP parameter {name}: {value}")
        for name, minimum, maximum in (
            ("iv_multiplier", 0.1, math.inf), ("risk_free_rate", -math.inf, math.inf),
            ("strike_step", 0.01, math.inf), ("target_delta", 0.05, 0.90),
            ("roll_delta", 0.06, 0.99), ("cash_limit", 0.0, math.inf),
            ("half_spread", 0.0, math.inf),
            ("fixed_iv", 0.01, math.inf),
        ):
            value = getattr(self, name)
            if name == "fixed_iv" and value is None:
                continue
            if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
                raise ValueError(f"Invalid numeric CSP parameter {name}: {value}")
        if self.target_delta >= self.roll_delta:
            raise ValueError("Target absolute delta must be below the roll threshold.")
        if type(self.enable_rolls) is not bool:
            raise ValueError("enable_rolls must be true or false.")


def load_ruleset(path: Path | None = None) -> tuple[Rules, dict]:
    path = DEFAULT_RULESET_PATH if path is None else path
    ruleset = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(ruleset, dict) or ruleset.get("schema_version") != 1 or ruleset.get("strategy") != "csp_wheel":
        raise ValueError(f"Unsupported CSP wheel ruleset: {path}")
    parameters = ruleset.get("parameters")
    if not isinstance(parameters, dict):
        raise ValueError(f"Missing CSP wheel parameters: {path}")
    # Older rulesets recorded per-contract fees before commission became fixed.
    parameters.pop("fee", None)
    try:
        rules = Rules(**parameters)
    except TypeError as exc:
        raise ValueError(f"Invalid CSP wheel parameters: {exc}") from exc
    fit = ruleset.get("optimization_result")
    return rules, fit if isinstance(fit, dict) else {}


def load_rules(path: Path | None = None) -> Rules:
    return load_ruleset(path)[0]


@dataclass(frozen=True)
class Bar:
    day: date
    close: float


def read_bars(path: Path) -> list[Bar]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = csv.DictReader(handle)
        if not {"timestamp", "close"}.issubset(rows.fieldnames or ()):
            raise ValueError("Daily CSV must contain timestamp and close columns.")
        bars = [Bar(date.fromisoformat(row["timestamp"][:10]), float(row["close"])) for row in rows]
    if not bars or len({bar.day for bar in bars}) != len(bars):
        raise ValueError("The CSV must contain daily bars with one row per date.")
    if any(not math.isfinite(bar.close) or bar.close <= 0 for bar in bars):
        raise ValueError("Daily closing prices must be finite and positive.")
    return sorted(bars, key=lambda bar: bar.day)


@dataclass(frozen=True)
class Volatility:
    realized: float
    threshold: float
    iv: float

    @property
    def high(self) -> bool:
        return self.realized >= self.threshold


def realized_volatility_series(bars: list[Bar], window: int) -> list[float]:
    returns = [math.log(current.close / previous.close) for previous, current in zip(bars, bars[1:])]
    return [
        pstdev(returns[index - window:index]) * math.sqrt(252)
        for index in range(window, len(bars))
    ]


def volatility_series(bars: list[Bar], rules: Rules, *, realized: list[float] | None = None) -> list[Volatility | None]:
    if realized is None:
        realized = realized_volatility_series(bars, rules.rv_days)
    rank = math.ceil(rules.regime_days * rules.regime_percentile / 100) - 1
    readings: list[Volatility | None] = [None] * min(len(bars), rules.rv_days + rules.regime_days)
    for index in range(rules.regime_days, len(realized)):
        current = realized[index]
        threshold = sorted(realized[index - rules.regime_days:index])[rank]
        iv = rules.fixed_iv if rules.fixed_iv is not None else max(0.05, current * rules.iv_multiplier)
        readings.append(Volatility(current, threshold, iv))
    return readings


def normal_cdf(value: float) -> float:
    # Use the Pine approximation so the strike and delta boundaries agree.
    absolute = abs(value)
    p = 1.0 / (1.0 + 0.2316419 * absolute)
    polynomial = p * (0.319381530 + p * (-0.356563782 + p * (1.781477937 + p * (-1.821255978 + p * 1.330274429))))
    upper = 0.3989422804014327 * math.exp(-0.5 * absolute ** 2) * polynomial
    return upper if value < 0 else 1.0 - upper


def target_d1(target_delta: float) -> float:
    lower, upper = -8.0, 8.0
    for _ in range(30):
        mid = (lower + upper) / 2
        if normal_cdf(mid) < 1.0 - target_delta:
            lower = mid
        else:
            upper = mid
    return (lower + upper) / 2


def put_model(spot: float, strike: float, days: int, iv: float, rate: float) -> tuple[float, float]:
    if days <= 0:
        return max(0.0, strike - spot), float(spot < strike)
    years = days / 365.0
    vol_time = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv ** 2) * years) / vol_time
    delta = normal_cdf(-d1)
    european = strike * math.exp(-rate * years) * normal_cdf(vol_time - d1) - spot * delta
    return max(0.0, strike - spot, european), delta


def choose_strike(spot: float, days: int, iv: float, rules: Rules, d1: float) -> tuple[float, float, float]:
    years = days / 365.0
    raw = spot * math.exp((rules.risk_free_rate + 0.5 * iv ** 2) * years - d1 * iv * math.sqrt(years))
    lower = math.floor(raw / rules.strike_step) * rules.strike_step
    upper = lower + rules.strike_step
    lower_mark, lower_delta = put_model(spot, max(lower, rules.strike_step), days, iv, rules.risk_free_rate)
    upper_mark, upper_delta = put_model(spot, upper, days, iv, rules.risk_free_rate)
    if upper_delta <= rules.roll_delta and (
        lower < rules.strike_step or abs(upper_delta - rules.target_delta) < abs(lower_delta - rules.target_delta)
    ):
        return upper, upper_mark, upper_delta
    return max(lower, rules.strike_step), lower_mark, lower_delta


def friday_days(day: date, minimum_days: int) -> int:
    return minimum_days + (4 - day.weekday() - minimum_days) % 7


@dataclass(frozen=True)
class Put:
    quantity: int
    strike: float
    expiry: date

    @property
    def collateral(self) -> float:
        return self.strike * self.quantity * SHARES_PER_CONTRACT


@dataclass(frozen=True)
class Event:
    day: date
    action: str
    put: Put
    replacement: Put | None = None
    sell_credit: float = 0.0
    buyback_cost: float = 0.0
    fees: float = 0.0
    spot: float | None = None
    running_pnl: float | None = None
    open_puts: int | None = None
    assigned_shares: int | None = None

    @property
    def cash(self) -> float:
        return self.sell_credit - self.buyback_cost - self.fees

    def execution_cost(self, half_spread: float) -> float:
        if self.action not in {"SELL", "ROLL"}:
            return 0.0
        legs = 2 if self.replacement is not None else 1
        return self.fees + legs * half_spread * self.put.quantity * SHARES_PER_CONTRACT


@dataclass
class Portfolio:
    puts: list[Put] = field(default_factory=list)
    assigned_lots: int = 0
    assigned_cost: float = 0.0
    last_entry: int | None = None
    option_cash: float = 0.0

    @property
    def open_contracts(self) -> int:
        return sum(put.quantity for put in self.puts)

    @property
    def committed(self) -> float:
        return self.assigned_cost + sum(put.collateral for put in self.puts)


@dataclass
class Review:
    events: list[Event] = field(default_factory=list)
    held: list[tuple[Put, float, str]] = field(default_factory=list)
    entry_status: str = ""


def review_day(
    state: Portfolio, bar: Bar, index: int, vol: Volatility, rules: Rules, d1: float, *,
    entry_history_known: bool = True,
) -> Review:
    review = Review()

    def record_event(event: Event) -> None:
        review.events.append(replace(
            event, spot=bar.close, open_puts=state.open_contracts,
            assigned_shares=state.assigned_lots * SHARES_PER_CONTRACT,
        ))

    for position in range(len(state.puts) - 1, -1, -1):
        put = state.puts[position]
        days = (put.expiry - bar.day).days
        if days <= 0:
            if bar.close < put.strike:
                state.assigned_lots += put.quantity
                state.assigned_cost += put.collateral
                action = "ASSIGN"
            else:
                action = "EXPIRE"
            state.puts.pop(position)
            record_event(Event(bar.day, action, put))
            continue

        mark, delta = put_model(bar.close, put.strike, days, vol.iv, rules.risk_free_rate)
        if not rules.enable_rolls or delta <= rules.roll_delta:
            reason = "rolls disabled" if not rules.enable_rolls else "delta at or below roll threshold"
            review.held.append((put, delta, reason))
            continue

        replacement_days = friday_days(bar.day, max(rules.roll_dte, days + 7))
        strike, replacement_mark, replacement_delta = choose_strike(bar.close, replacement_days, vol.iv, rules, d1)
        replacement = Put(put.quantity, strike, bar.day + timedelta(days=replacement_days))
        bid = replacement_mark - rules.half_spread
        if replacement_delta > rules.roll_delta or bid <= 0:
            review.held.append((put, delta, "replacement exceeds roll delta or has no positive modeled bid"))
            continue
        if rules.cash_limit and state.committed - put.collateral + replacement.collateral > rules.cash_limit:
            review.held.append((put, delta, "replacement exceeds cash limit"))
            continue

        shares = put.quantity * SHARES_PER_CONTRACT
        state.puts[position] = replacement
        record_event(Event(
            bar.day, "ROLL", put, replacement, bid * shares, (mark + rules.half_spread) * shares,
            fees=COMMISSION_PER_TRADE,
        ))

    entry, review.entry_status = entry_event(state, bar, index, vol, rules, d1, entry_history_known)
    if entry is not None:
        state.puts.append(entry.put)
        state.last_entry = index
        record_event(entry)
    state.option_cash += sum(event.cash for event in review.events)
    return review


def entry_event(
    state: Portfolio, bar: Bar, index: int, vol: Volatility, rules: Rules, d1: float, entry_history_known: bool,
) -> tuple[Event | None, str]:
    if not vol.high:
        return None, "realized volatility below entry threshold"
    if not entry_history_known:
        return None, "last entry date needed to check spacing"
    if state.last_entry is not None and index - state.last_entry < rules.entry_spacing:
        return None, "entry spacing not met"
    quantity = min(rules.tranche_size, rules.contract_limit - state.open_contracts - state.assigned_lots)
    if quantity <= 0:
        return None, "contract limit reached"
    days = friday_days(bar.day, max(20, rules.entry_dte - 3))
    if days > 40:
        days -= 7
    strike, mark, delta = choose_strike(bar.close, days, vol.iv, rules, d1)
    if rules.cash_limit:
        quantity = min(quantity, math.floor((rules.cash_limit - state.committed) / (strike * SHARES_PER_CONTRACT)))
    if quantity <= 0:
        return None, "cash limit reached"
    bid = mark - rules.half_spread
    if delta > rules.roll_delta or bid <= 0:
        return None, "put exceeds roll delta or has no positive modeled bid"
    put = Put(quantity, strike, bar.day + timedelta(days=days))
    return Event(bar.day, "SELL", put, sell_credit=bid * quantity * SHARES_PER_CONTRACT,
                 fees=COMMISSION_PER_TRADE), "entry signal"


@dataclass
class Backtest:
    state: Portfolio = field(default_factory=Portfolio)
    events: list[Event] = field(default_factory=list)
    first_day: date | None = None
    last_day: date | None = None
    pnl: float = 0.0
    liability: float = 0.0
    max_delta: float | None = None
    max_drawdown: float = 0.0
    peak_open: int = 0
    peak_committed: float = 0.0


def run_backtest(
    bars: list[Bar], rules: Rules, start: date | None = None, end: date | None = None, *,
    realized: list[float] | None = None,
) -> Backtest:
    if not bars:
        raise ValueError("The CSV contains no daily bars.")
    end = end or bars[-1].day
    if start is None:
        start = bars[0].day if rules.lookback_days is None else end - timedelta(days=rules.lookback_days - 1)
    if start > end:
        raise ValueError("The start date must be on or before the end date.")

    result = Backtest()
    d1 = target_d1(rules.target_delta)
    peak_pnl = 0.0
    readings = volatility_series(bars, rules, realized=realized)
    for index, (bar, vol) in enumerate(zip(bars, readings)):
        if vol is None or not start <= bar.day <= end:
            continue
        result.first_day = result.first_day or bar.day
        result.last_day = bar.day
        state = result.state
        events = review_day(state, bar, index, vol, rules, d1).events
        marks = [
            (put.quantity, *put_model(bar.close, put.strike, (put.expiry - bar.day).days, vol.iv, rules.risk_free_rate))
            for put in state.puts
        ]
        result.liability = sum(quantity * mark * SHARES_PER_CONTRACT for quantity, mark, _ in marks)
        result.max_delta = max((delta for _, _, delta in marks), default=None)
        stock_value = state.assigned_lots * SHARES_PER_CONTRACT * bar.close
        result.pnl = state.option_cash - result.liability + stock_value - state.assigned_cost
        # At the same close, buying or selling at the mark leaves marked P&L unchanged.
        # Walk back through the fills by adding their spread and fees. Expiration and
        # assignment also leave marked P&L unchanged because they settle at intrinsic value.
        running_pnl = result.pnl
        marked_events = []
        for event in reversed(events):
            marked_events.append(replace(event, running_pnl=running_pnl))
            running_pnl += event.execution_cost(rules.half_spread)
        result.events.extend(reversed(marked_events))
        peak_pnl = max(peak_pnl, result.pnl)
        result.max_drawdown = max(result.max_drawdown, peak_pnl - result.pnl)
        result.peak_open = max(result.peak_open, state.open_contracts)
        result.peak_committed = max(result.peak_committed, state.committed)

    if result.first_day is None:
        minimum = rules.rv_days + rules.regime_days + 1
        raise ValueError(f"No modeled bars in the selected window. At least {minimum} daily closes are needed for volatility warmup.")
    return result


def add_backtest_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("csv", type=Path, help="Daily OHLC CSV from ibkr_historical.py")
    parser.add_argument("--ruleset", type=Path, help="CSP wheel ruleset JSON (default: data/csp_wheel_rules.json)")
    parser.add_argument(
        "--start-date", "--start", dest="start", type=date.fromisoformat, metavar="YYYY-MM-DD",
        help="First date eligible for trades. Earlier CSV bars are used for volatility warmup.",
    )
    parser.add_argument("--end", type=date.fromisoformat, help="Inclusive end date (default: last CSV bar)")


def describe_event(event: Event) -> str:
    put = event.put
    line = f"{event.day}  {event.action:<6} {put.quantity:>2} x {put.expiry} {put.strike:g} P"
    if event.replacement is not None:
        line += f" -> {event.replacement.expiry} {event.replacement.strike:g} P"
    if event.action in {"SELL", "ROLL"}:
        line += f"  modeled net cash {event.cash:,.2f}"
    return line


def print_block(title: str, rows: list[tuple[str, str]]) -> None:
    label_width = max(len(label) for label, _ in rows)
    width = max(len(title), label_width + 2 + max(len(value) for _, value in rows))
    border = f"+{'-' * (width + 2)}+"
    print(border)
    print(f"| {title:^{width}} |")
    print(border)
    for label, value in rows:
        print(f"| {label:<{label_width}}  {value:<{width - label_width - 2}} |")
    print(border)


def print_rules(rules: Rules, args: argparse.Namespace, bars: list[Bar], fit: dict) -> None:
    window_end = args.end or bars[-1].day
    if args.start is None and rules.lookback_days is not None:
        window = f"{rules.lookback_days} calendar days through {window_end}"
    else:
        window = f"{args.start or bars[0].day} through {window_end}"
    iv = (f"Fixed at {rules.fixed_iv:.2%}" if rules.fixed_iv is not None else
          f"Realized volatility x {rules.iv_multiplier:g} with a 5% floor")
    rolls = (f"Absolute delta > {rules.roll_delta:.2f} with replacement at least "
             f"{rules.roll_dte} DTE and 7 days beyond current expiry" if rules.enable_rolls else "Disabled")
    sources = [
        ("Ruleset", str(args.ruleset or DEFAULT_RULESET_PATH)),
        ("Input CSV", str(args.csv)),
        ("CSV date range", f"{bars[0].day} through {bars[-1].day} ({len(bars):,} bars)"),
    ]
    if fitted_csv := fit.get("dataset"):
        sources.append(("Fitted on", str(fitted_csv)))
        if fit.get("start") and fit.get("end"):
            sources.append(("Fitted window", f"{fit['start']} through {fit['end']}"))
        if args.csv.name != fitted_csv:
            sources.append(("Dataset comparison", "Cross-dataset backtest. The optimizer used a different CSV."))
    print_block("RULES", [
        *sources,
        ("Requested window", window),
        ("Entry volatility", f"{rules.rv_days}-bar realized vol at or above percentile {rules.regime_percentile} "
                              f"of {rules.regime_days} prior readings"),
        ("Modeled IV", iv),
        ("Entry expiry", f"{rules.entry_dte} DTE target within 20-40 DTE on calendar Fridays"),
        ("Strike selection", f"{rules.strike_step:g} strike grid with absolute delta target {rules.target_delta:.2f} "
                             f"and ceiling {rules.roll_delta:.2f}"),
        ("Entry size and spacing", f"Up to {rules.tranche_size} contracts per entry, at least "
                                   f"{rules.entry_spacing} trading bars apart"),
        ("Rolls", rolls),
        ("Contract cap", f"{rules.contract_limit} combined short puts and assigned lots"),
        ("Cash cap", f"{rules.cash_limit:,.2f}" if rules.cash_limit else "Disabled"),
        ("Assignment", f"In-the-money puts settle into {SHARES_PER_CONTRACT} shares per contract"),
        ("Pricing rate", f"{rules.risk_free_rate:.2%}"),
        ("Modeled fill costs", f"{rules.half_spread:.2f} half-spread per share and ${COMMISSION_PER_TRADE:.2f} per sell or roll"),
    ])


def print_trades(events: list[Event]) -> None:
    print("\nTRADES")
    columns = ("Date", "Action", "Qty", "Position", "Spot", "Expiry", "Strike", "New expiry", "New strike",
               "Sell credit", "Buyback", "Fees", "Net cash", "Running P&L")
    rows = []
    for event in events:
        replacement = event.replacement
        option_trade = event.action in {"SELL", "ROLL"}
        position = "-"
        if event.open_puts is not None and event.assigned_shares is not None:
            position = f"{event.open_puts} puts / {event.assigned_shares:,} sh"
        rows.append((
            event.day.isoformat(), event.action, str(event.put.quantity), position,
            f"{event.spot:,.2f}" if event.spot is not None else "-", event.put.expiry.isoformat(),
            f"{event.put.strike:.2f}", replacement.expiry.isoformat() if replacement else "-",
            f"{replacement.strike:.2f}" if replacement else "-",
            f"{event.sell_credit:,.2f}" if option_trade else "-",
            f"{event.buyback_cost:,.2f}" if replacement else "-",
            f"{event.fees:,.2f}" if option_trade else "-",
            f"{event.cash:,.2f}" if option_trade else "-",
            f"{event.running_pnl:,.2f}" if event.running_pnl is not None else "-",
        ))
    widths = [max(map(len, cells)) for cells in zip(columns, *rows)]
    print(" | ".join(label.ljust(width) for label, width in zip(columns, widths)))
    print("-+-".join("-" * width for width in widths))
    numeric = {"Qty", "Spot", "Strike", "New strike", "Sell credit", "Buyback", "Fees", "Net cash", "Running P&L"}
    for row in rows:
        print(" | ".join(
            value.rjust(width) if label in numeric else value.ljust(width)
            for label, width, value in zip(columns, widths, row)
        ))
    if not rows:
        print("No trade events in the modeled window.")


def print_results(result: Backtest) -> None:
    sell_credits = sum(event.sell_credit for event in result.events)
    buybacks_and_fees = sum(event.buyback_cost + event.fees for event in result.events)
    roll_cash = sum(event.cash for event in result.events if event.action == "ROLL")
    counts = {action: sum(event.put.quantity for event in result.events if event.action == action)
              for action in ("SELL", "ROLL", "EXPIRE", "ASSIGN")}
    print()
    print_block("RESULTS", [
        ("Modeled window", f"{result.first_day} through {result.last_day}"),
        ("Net marked P&L", f"{result.pnl:,.2f}"),
        ("Max drawdown", f"{result.max_drawdown:,.2f}"),
        ("Gross sell credits", f"{sell_credits:,.2f}"),
        ("Buybacks and fees", f"{buybacks_and_fees:,.2f}"),
        ("Net option cash", f"{result.state.option_cash:,.2f}"),
        ("Net cash from rolls", f"{roll_cash:,.2f}"),
        ("Open put liability", f"{result.liability:,.2f}"),
        ("Contracts sold", str(counts["SELL"])),
        ("Contracts rolled", str(counts["ROLL"])),
        ("Contracts expired worthless", str(counts["EXPIRE"])),
        ("Contracts assigned", str(counts["ASSIGN"])),
        ("Open puts", str(result.state.open_contracts)),
        ("Peak open puts", str(result.peak_open)),
        ("Assigned shares", str(result.state.assigned_lots * SHARES_PER_CONTRACT)),
        ("Peak cash committed", f"{result.peak_committed:,.2f}"),
        ("Largest open absolute delta", f"{result.max_delta:.3f}" if result.max_delta is not None else "None"),
    ])


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="With no date flags, a fitted ruleset replays its saved dates on the fitted CSV.",
    )
    add_backtest_arguments(parser)
    parser.add_argument("--trades", action="store_true", help="Print the modeled trade and assignment ledger")
    args = parser.parse_args()
    try:
        rules, fit = load_ruleset(args.ruleset)
        if args.start is None and args.end is None and args.csv.name == fit.get("dataset"):
            if isinstance(fit.get("start"), str) and isinstance(fit.get("end"), str):
                args.start, args.end = date.fromisoformat(fit["start"]), date.fromisoformat(fit["end"])
        bars = read_bars(args.csv)
        result = run_backtest(bars, rules, args.start, args.end)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print_rules(rules, args, bars, fit)
    if args.trades:
        print_trades(result.events)
    print_results(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
