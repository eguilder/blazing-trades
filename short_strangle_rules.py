"""Shared short-strangle rules; select a file with SHORT_STRANGLE_RULESET or configure_ruleset(path)."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


DEFAULT_RULESET_PATH = Path(__file__).resolve().parent / "data" / "short_strangle_rules.json"
DEFAULT_HEDGE_MIN_SPOT = 500
RULESET_PATH = Path(os.environ.get("SHORT_STRANGLE_RULESET", DEFAULT_RULESET_PATH))
REQUIRED_PARAMETERS = (
    "entry_dte", "entry_delta", "replacement_delta", "alert_delta", "threat_delta",
    "close_review_delta", "hedge_min_spot", "hedge_max_call_delta", "hedge_min_untested_delta",
    "hedge_max_untested_delta", "hedge_max_hold_days", "vol_spike_ratio", "roll_dte",
    "early_reposition_min_dte", "early_reposition_max_dte",
    "long_reposition_min_dte",
    "low_delta_trigger", "low_delta_replace_below", "vol_window",
    "vol_baseline_window", "contract_multiplier", "shares_per_contract",
    "single_leg_keep_delta_min", "low_delta_replacement_target",
)


def load_ruleset(path: str | Path | None = None) -> dict:
    """Load and validate a ruleset, defaulting to the selected active file."""
    selected_path = Path(path) if path is not None else RULESET_PATH
    with selected_path.open(encoding="utf-8") as handle:
        ruleset = json.load(handle)
    if (
        not isinstance(ruleset, dict)
        or ruleset.get("schema_version") != 1
        or not isinstance(ruleset.get("parameters"), dict)
    ):
        raise ValueError(f"Unsupported short-strangle ruleset: {selected_path}")
    parameters = ruleset["parameters"]
    # Keep customized rulesets saved before the single-leg safeguard usable.
    if "single_leg_keep_delta_min" not in parameters:
        parameters["single_leg_keep_delta_min"] = parameters.pop("single_leg_untested_delta_max", 0.15)
    else:
        parameters.pop("single_leg_untested_delta_max", None)
    parameters.setdefault("low_delta_replacement_target", 0.25)
    parameters.setdefault("hedge_min_spot", DEFAULT_HEDGE_MIN_SPOT)
    parameters.setdefault("hedge_max_hold_days", 3)
    # Older rulesets capped the long-DTE reposition window at 40 DTE.
    parameters.pop("long_reposition_max_dte", None)
    parameters.pop("early_reposition_max_delta", None)
    parameters.pop("early_reposition_max_total_delta", None)
    missing = [key for key in REQUIRED_PARAMETERS if key not in parameters]
    if missing:
        raise ValueError(f"Ruleset {selected_path} is missing parameters: {', '.join(missing)}")
    invalid = [
        key for key in REQUIRED_PARAMETERS
        if isinstance(parameters[key], bool)
        or not isinstance(parameters[key], (int, float))
        or not math.isfinite(parameters[key])
    ]
    if invalid:
        raise ValueError(f"Ruleset {selected_path} has non-numeric parameters: {', '.join(invalid)}")
    if parameters["hedge_min_spot"] < 0:
        raise ValueError(f"Ruleset {selected_path} hedge_min_spot must be nonnegative")
    for key in ("risk_reposition_delta", "risk_roll_delta"):
        if key not in parameters:
            continue
        risk_delta = parameters[key]
        if isinstance(risk_delta, bool) or not isinstance(risk_delta, (int, float)) or not 0 < risk_delta <= 1:
            raise ValueError(f"Ruleset {selected_path} {key} must be greater than 0 and at most 1")
    hedge_max_hold_days = parameters["hedge_max_hold_days"]
    if int(hedge_max_hold_days) != hedge_max_hold_days or hedge_max_hold_days < 1:
        raise ValueError(f"Ruleset {selected_path} hedge_max_hold_days must be a positive whole number")
    return ruleset


def configure_ruleset(path: str | Path | None = None) -> dict:
    """Select the active ruleset and refresh the module's parameter constants."""
    global RULESET_PATH, RULESET, PARAMETERS
    global ENTRY_DTE, ENTRY_DELTA, REPLACEMENT_DELTA, ALERT_DELTA, THREAT_DELTA
    global CLOSE_REVIEW_DELTA, HEDGE_MIN_SPOT, HEDGE_MAX_CALL_DELTA, HEDGE_MIN_UNTESTED_DELTA
    global HEDGE_MAX_UNTESTED_DELTA, HEDGE_MAX_HOLD_DAYS, VOL_SPIKE_RATIO, ROLL_DTE
    global EARLY_REPOSITION_MIN_DTE, EARLY_REPOSITION_MAX_DTE
    global LONG_REPOSITION_MIN_DTE, LONG_REPOSITION_DELTA
    global LOW_DELTA_TRIGGER, LOW_DELTA_REPLACE_BELOW, VOL_WINDOW
    global VOL_BASELINE_WINDOW, CONTRACT_MULTIPLIER, SHARES_PER_CONTRACT
    global SINGLE_LEG_KEEP_DELTA_MIN, LOW_DELTA_REPLACEMENT_TARGET

    selected_path = Path(path) if path is not None else RULESET_PATH
    selected = load_ruleset(selected_path)
    RULESET_PATH = selected_path
    RULESET = selected
    PARAMETERS = selected["parameters"]
    ENTRY_DTE = int(PARAMETERS["entry_dte"])
    ENTRY_DELTA = float(PARAMETERS["entry_delta"])
    REPLACEMENT_DELTA = float(PARAMETERS["replacement_delta"])
    ALERT_DELTA = float(PARAMETERS["alert_delta"])
    THREAT_DELTA = float(PARAMETERS["threat_delta"])
    CLOSE_REVIEW_DELTA = float(PARAMETERS["close_review_delta"])
    HEDGE_MIN_SPOT = float(PARAMETERS["hedge_min_spot"])
    HEDGE_MAX_CALL_DELTA = float(PARAMETERS["hedge_max_call_delta"])
    HEDGE_MIN_UNTESTED_DELTA = float(PARAMETERS["hedge_min_untested_delta"])
    HEDGE_MAX_UNTESTED_DELTA = float(PARAMETERS["hedge_max_untested_delta"])
    HEDGE_MAX_HOLD_DAYS = int(PARAMETERS["hedge_max_hold_days"])
    VOL_SPIKE_RATIO = float(PARAMETERS["vol_spike_ratio"])
    ROLL_DTE = int(PARAMETERS["roll_dte"])
    EARLY_REPOSITION_MIN_DTE = int(PARAMETERS["early_reposition_min_dte"])
    EARLY_REPOSITION_MAX_DTE = int(PARAMETERS["early_reposition_max_dte"])
    LONG_REPOSITION_MIN_DTE = int(PARAMETERS["long_reposition_min_dte"])
    LONG_REPOSITION_DELTA = THREAT_DELTA
    LOW_DELTA_TRIGGER = float(PARAMETERS["low_delta_trigger"])
    LOW_DELTA_REPLACE_BELOW = float(PARAMETERS["low_delta_replace_below"])
    VOL_WINDOW = int(PARAMETERS["vol_window"])
    VOL_BASELINE_WINDOW = int(PARAMETERS["vol_baseline_window"])
    CONTRACT_MULTIPLIER = int(PARAMETERS["contract_multiplier"])
    SHARES_PER_CONTRACT = int(PARAMETERS["shares_per_contract"])
    SINGLE_LEG_KEEP_DELTA_MIN = float(PARAMETERS["single_leg_keep_delta_min"])
    LOW_DELTA_REPLACEMENT_TARGET = float(PARAMETERS["low_delta_replacement_target"])
    return RULESET


_RULESET_ATTRIBUTES = {key.upper() for key in REQUIRED_PARAMETERS} | {
    "RULESET", "PARAMETERS", "LONG_REPOSITION_DELTA",
}


def __getattr__(name: str):
    """Load the default rules only when a caller requests a configured value."""
    if name not in _RULESET_ATTRIBUTES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    configure_ruleset()
    return globals()[name]


def _easter_sunday(year: int) -> date:
    """Return Gregorian Easter Sunday, used to identify Good Friday expiry shifts."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def monthly_expiry_for_month(year: int, month: int) -> date:
    """Third-Friday standard monthly option expiration, holiday-adjusted to Thursday."""
    first = date(year, month, 1)
    days_to_friday = (4 - first.weekday()) % 7
    expiry = first + timedelta(days=days_to_friday + 14)
    good_friday = _easter_sunday(year) - timedelta(days=2)
    market_closed_friday = expiry == good_friday
    if year >= 2022:
        juneteenth = date(year, 6, 19)
        if juneteenth.weekday() == 5:
            juneteenth -= timedelta(days=1)
        elif juneteenth.weekday() == 6:
            juneteenth += timedelta(days=1)
        market_closed_friday = market_closed_friday or expiry == juneteenth
    return expiry - timedelta(days=1) if market_closed_friday else expiry


def is_monthly_expiry(value: date | str) -> bool:
    """Whether a date is a standard U.S. equity monthly option expiration."""
    if isinstance(value, str):
        normalized = value.replace("-", "")
        if len(normalized) != 8 or not normalized.isdigit():
            return False
        try:
            expiry = date(int(normalized[:4]), int(normalized[4:6]), int(normalized[6:8]))
        except ValueError:
            return False
    else:
        expiry = value
    return expiry == monthly_expiry_for_month(expiry.year, expiry.month)


def next_monthly_expiry(on_or_after: date) -> date:
    """Find the first standard monthly expiry on or after a target date."""
    year, month = on_or_after.year, on_or_after.month
    for _ in range(24):
        expiry = monthly_expiry_for_month(year, month)
        if expiry >= on_or_after:
            return expiry
        month += 1
        if month == 13:
            month, year = 1, year + 1
    raise ValueError(f"Could not find a monthly expiration on or after {on_or_after}")


@dataclass(frozen=True)
class RuleDecision:
    action: str
    reasons: tuple[str, ...]
    replacement_rights: tuple[str, ...] = ()
    hold_checks: tuple[tuple[str, tuple[tuple[str, bool], ...]], ...] = ()
    hold_alert: bool = False
    reason_alerts: tuple[tuple[str, bool], ...] = ()


def classify_position(
    *,
    dte: int,
    put_delta: float | None,
    call_delta: float | None,
    spot: float | None = None,
    put_strike: float | None = None,
    call_strike: float | None = None,
    put_iv: float | None = None,
    call_iv: float | None = None,
    historical_vol: float | None = None,
    alert_delta: float | None = None,
    threat_delta: float | None = None,
    close_review_delta: float | None = None,
    vol_spike_ratio: float | None = None,
    single_leg_keep_delta_min: float | None = None,
    explain_hold: bool = False,
) -> RuleDecision:
    """Apply the shared precedence rules to a short strangle snapshot."""
    if "RULESET" not in globals():
        configure_ruleset()
    alert_delta = ALERT_DELTA if alert_delta is None else alert_delta
    threat_delta = THREAT_DELTA if threat_delta is None else threat_delta
    close_review_delta = CLOSE_REVIEW_DELTA if close_review_delta is None else close_review_delta
    vol_spike_ratio = VOL_SPIKE_RATIO if vol_spike_ratio is None else vol_spike_ratio
    single_leg_keep_delta_min = (
        SINGLE_LEG_KEEP_DELTA_MIN
        if single_leg_keep_delta_min is None else single_leg_keep_delta_min
    )
    if put_delta is None or call_delta is None:
        return RuleDecision("HOLD", ("model delta unavailable for the short legs",))

    abs_put = abs(put_delta)
    abs_call = abs(call_delta)
    max_delta = max(abs_put, abs_call)
    put_breach = spot is not None and put_strike is not None and spot <= put_strike
    call_breach = spot is not None and call_strike is not None and spot >= call_strike
    strike_breach = put_breach or call_breach
    vol_spike = (
        historical_vol is not None
        and historical_vol > 0
        and any(
            iv is not None and iv >= historical_vol * vol_spike_ratio
            for iv in (put_iv, call_iv)
        )
    )

    def adjustment_rights(triggered: tuple[str, ...]) -> tuple[tuple[str, ...], str]:
        """Keep one leg only when its absolute delta clears the configured floor."""
        if len(triggered) != 1:
            return ("P", "C"), "both legs are changed because both meet the action condition"
        right = triggered[0]
        other_delta = abs_call if right == "P" else abs_put
        if other_delta < single_leg_keep_delta_min:
            return ("P", "C"), (
                f"both legs are changed because the untested leg absolute delta "
                f"({other_delta:.3f}) is below {single_leg_keep_delta_min:.2f}; "
                f"tighten it toward {LOW_DELTA_REPLACEMENT_TARGET:.2f}"
            )
        return (right,), (
            f"only the {right} leg is changed; the untested leg absolute delta "
            f"({other_delta:.3f}) is at least {single_leg_keep_delta_min:.2f} and stays unchanged"
        )

    # At or below the configured roll threshold, threatened legs are handled
    # before the review-only close condition.
    risk_delta = PARAMETERS.get("risk_reposition_delta")
    risk_roll_delta = PARAMETERS.get("risk_roll_delta")
    roll_delta = min(value for value in (alert_delta, risk_delta, risk_roll_delta) if value is not None)
    roll_window = dte <= ROLL_DTE
    roll_threat = max_delta >= roll_delta
    if roll_window and roll_threat:
        return RuleDecision(
            "ROLL",
            (f"DTE is {ROLL_DTE} or less and a short leg is threatened; roll both legs into the same new expiration",),
            ("P", "C"),
        )

    close_threat = max_delta >= close_review_delta
    if close_threat and (vol_spike or strike_breach):
        reasons = [f"short-leg delta is at least {close_review_delta:.2f}"]
        if vol_spike:
            reasons.append("option volatility is elevated versus its historical baseline")
        if strike_breach:
            reasons.append("spot has breached a short strike")
        return RuleDecision("TEMPORARY_CLOSE_REVIEW", tuple(reasons))

    if risk_roll_delta is not None and max_delta >= risk_roll_delta:
        return RuleDecision("ROLL", (
            f"short-leg absolute delta reached the {risk_roll_delta:.2f} risk roll threshold; roll both legs to a later monthly expiry",
        ), ("P", "C"))

    if risk_delta is not None and not roll_window and max_delta >= risk_delta:
        triggered = tuple(right for right, delta in (("P", abs_put), ("C", abs_call)) if delta >= risk_delta)
        rights, scope_reason = adjustment_rights(triggered)
        return RuleDecision("REPOSITION", (
            f"short-leg absolute delta reached the {risk_delta:.2f} risk threshold at {dte} DTE",
            scope_reason,
        ), rights)

    below_alert = abs_put < alert_delta and abs_call < alert_delta
    low_delta = min(abs_put, abs_call) < LOW_DELTA_TRIGGER
    if below_alert and low_delta:
        rights = tuple(right for right, delta in (("P", abs_put), ("C", abs_call)) if delta < LOW_DELTA_REPLACE_BELOW)
        rights, scope_reason = adjustment_rights(rights)
        return RuleDecision("REPOSITION", (
            f"both short-leg deltas are below {alert_delta:.2f}, but at least one is below {LOW_DELTA_TRIGGER:.2f}",
            f"tighten only legs below {LOW_DELTA_REPLACE_BELOW:.2f} toward {LOW_DELTA_REPLACEMENT_TARGET:.2f} delta",
            scope_reason,
        ), rights)

    early_window = EARLY_REPOSITION_MIN_DTE <= dte <= EARLY_REPOSITION_MAX_DTE
    alert_reached = max_delta >= alert_delta
    if early_window and alert_reached:
        rights = tuple(right for right, delta in (("P", abs_put), ("C", abs_call)) if delta >= alert_delta)
        rights, scope_reason = adjustment_rights(rights)
        return RuleDecision("REPOSITION", (
            f"DTE is above {ROLL_DTE}, so repositioning is preferred over an early full roll",
            f"a short leg reached the {alert_delta:.2f} absolute-delta alert inside the early reposition window",
            scope_reason,
        ), rights)

    long_window = dte > LONG_REPOSITION_MIN_DTE
    threatened = max_delta >= threat_delta
    if long_window and threatened:
        rights = tuple(right for right, delta in (("P", abs_put), ("C", abs_call)) if delta >= threat_delta)
        rights, scope_reason = adjustment_rights(rights)
        return RuleDecision("REPOSITION", (
            f"DTE is above {LONG_REPOSITION_MIN_DTE} and a short-leg delta is at least {threat_delta:.2f}, so repositioning is preferred over an early full roll",
            scope_reason,
        ), rights)

    if max_delta < alert_delta:
        reason = f"both short-leg deltas remain below the {alert_delta:.2f} alert threshold"
    else:
        reason = (
            f"short-leg delta reached the {alert_delta:.2f} alert threshold "
            f"(|P|={abs_put:.3f}, |C|={abs_call:.3f}), but no action rule's full "
            f"conditions were met at {dte} DTE"
        )
    if not explain_hold:
        return RuleDecision("HOLD", (reason,), hold_alert=alert_reached)

    # Capture the active rules here, before another symbol loads a different ruleset.
    early_days = (str(EARLY_REPOSITION_MIN_DTE) if EARLY_REPOSITION_MIN_DTE == EARLY_REPOSITION_MAX_DTE
                  else f"{EARLY_REPOSITION_MIN_DTE}–{EARLY_REPOSITION_MAX_DTE}")
    checks = []

    def add(name, *conditions):
        checks.append((name, conditions))

    def delta_check(limit, met):
        return f"Highest |Δ| ≥ {limit:.3f}", met

    add("Reposition", (f"DTE > {LONG_REPOSITION_MIN_DTE}", long_window),
        delta_check(threat_delta, threatened))
    add("Early reposition", (f"{early_days} DTE", early_window),
        (f"Alert at |Δ| ≥ {alert_delta:.3f}", alert_reached))
    add("Roll both legs", (f"DTE ≤ {ROLL_DTE}", roll_window),
        delta_check(roll_delta, roll_threat))
    if risk_roll_delta is not None:
        add("Risk roll", delta_check(risk_roll_delta, max_delta >= risk_roll_delta))
    if risk_delta is not None:
        add("Risk reposition", (f"DTE > {ROLL_DTE}", not roll_window),
            delta_check(risk_delta, max_delta >= risk_delta))
    add("Tighten low delta", (f"Both |Δ| < {alert_delta:.3f}", below_alert),
        (f"Lowest |Δ| < {LOW_DELTA_TRIGGER:.3f}", low_delta))
    add("Close review", delta_check(close_review_delta, close_threat),
        (f"Strike breach or IV ≥ {vol_spike_ratio:g} × HV", strike_breach or vol_spike))
    return RuleDecision("HOLD", (reason,), hold_checks=tuple(checks), hold_alert=alert_reached)

