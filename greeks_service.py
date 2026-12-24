import asyncio
import math
import os
import time
from collections import defaultdict

# IMPORTANT: create event loop before importing ib_insync
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

from flask import Flask, request, jsonify
from ib_insync import *
from ibkr_connection import connect_with_client_id_retry, preferred_client_id

# -----------------------------------------------------------------------------
# CONFIG
# -----------------------------------------------------------------------------

IB_HOST = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT = int(os.getenv("IB_PORT", "7496"))
IB_CLIENT_ID = preferred_client_id("IB_CLIENT_ID")

CACHE_SECONDS = 300

UNDERLYINGS = {

    "ADY": {
        "symbol": "ADYEN",
        "tradingClass": "ADY",
        "exchange": "FTA",
        "multiplier": 10,
        # Live IBKR/DeGiro reconciliation shows ADY quotes are per share:
        # 6.675 x 10 contracts x 10-share multiplier = 667.50. Both Greeks
        # and premium therefore use the ADY contract multiplier.
        "premiumMultiplier": 10
    },

    "ASL": {
        "symbol": "ASML",
        "tradingClass": "ASL",
        "exchange": "FTA",
        "multiplier": 100,
        "premiumMultiplier": 100
    },

    "BES": {
        "symbol": "BESI",
        "tradingClass": "BESI",
        "exchange": "FTA",
        "multiplier": 100,
        "premiumMultiplier": 100
    },

    "DSM": {
        "symbol": "DSFIR",
        "tradingClass": "DSM",
        "exchange": "FTA",
        "multiplier": 100,
        "premiumMultiplier": 100
    },

    "IMD": {
        "symbol": "IMCD",
        "tradingClass": "IMD",
        "exchange": "FTA",
        "multiplier": 100,
        "premiumMultiplier": 100
    },

    "ING": {
        "symbol": "ING",
        "tradingClass": "ING",
        "exchange": "FTA",
        "multiplier": 100,
        "premiumMultiplier": 100
    },

    "MT": {
        "symbol": "MT",
        "tradingClass": "MT",
        "exchange": "FTA",
        "multiplier": 100,
        "premiumMultiplier": 100
    }
}

# -----------------------------------------------------------------------------
# APP
# -----------------------------------------------------------------------------

app = Flask(__name__)

ib = IB()

cache = {}

# -----------------------------------------------------------------------------
# IBKR
# -----------------------------------------------------------------------------

def connect_ib():

    if ib.isConnected():
        return

    print("Connecting to IBKR...")

    client_id = connect_with_client_id_retry(ib, IB_HOST, IB_PORT, IB_CLIENT_ID)

    # delayed data
    ib.reqMarketDataType(3)

    print(f"Connected to IBKR with client ID {client_id}.")


# -----------------------------------------------------------------------------
# HELPERS
# -----------------------------------------------------------------------------

def cache_key(
    underlying,
    expiry,
    strike,
    right
):
    return (
        f"{underlying}_"
        f"{expiry}_"
        f"{strike}_"
        f"{right}"
    )


def build_contract(
    symbol,
    trading_class,
    exchange,
    expiry,
    strike,
    right
):

    return Option(
        symbol=symbol,
        lastTradeDateOrContractMonth=expiry,
        strike=float(strike),
        right=right,
        exchange=exchange,
        tradingClass=trading_class
    )


def build_result(
    row_id,
    key,
    underlying,
    multiplier,
    premium_multiplier,
    delta,
    theta,
    gamma,
    vega,
    *values,
    **kwargs
):

    # Keep the helper compatible with the original positional shape:
    # (underlying_price, in_the_money, qty, premium_price, premium_trace).
    # The service now supplies volatility and separate spot fields as well,
    # so its current shape is parsed explicitly below.
    if kwargs:
        implied_volatility = kwargs.get("implied_volatility")
        underlying_implied_volatility = kwargs.get("underlying_implied_volatility")
        historical_volatility = kwargs.get("historical_volatility")
        underlying_price = kwargs.get("underlying_price")
        underlying_spot_price = kwargs.get("underlying_spot_price")
        underlying_spot_is_live = kwargs.get("underlying_spot_is_live", False)
        underlying_change = kwargs.get("underlying_change")
        in_the_money = kwargs.get("in_the_money")
        qty = kwargs.get("qty", 1)
        premium_price = kwargs.get("premium_price")
        premium_trace = kwargs.get("premium_trace")
    elif len(values) <= 5:
        implied_volatility = None
        underlying_implied_volatility = None
        historical_volatility = None
        underlying_price = values[0] if len(values) > 0 else None
        underlying_spot_price = None
        underlying_spot_is_live = False
        underlying_change = None
        in_the_money = values[1] if len(values) > 1 else None
        qty = values[2] if len(values) > 2 else 1
        premium_price = values[3] if len(values) > 3 else None
        premium_trace = values[4] if len(values) > 4 else None
    elif len(values) == 11:
        (
            implied_volatility,
            underlying_implied_volatility,
            historical_volatility,
            underlying_price,
            underlying_spot_price,
            underlying_spot_is_live,
            underlying_change,
            in_the_money,
            qty,
            premium_price,
            premium_trace,
        ) = values
    else:
        raise TypeError(
            "build_result expects either the legacy five-value tail or "
            "the current eleven-value tail"
        )

    return {
        "rowId": row_id,
        "key": key,
        "underlying": underlying,
        "multiplier": multiplier,
        "premiumMultiplier": premium_multiplier,
        "delta": delta,
        "theta": theta,
        "gamma": gamma,
        "vega": vega,
        "impliedVolatility": implied_volatility,
        "underlyingImpliedVolatility": underlying_implied_volatility,
        "historicalVolatility": historical_volatility,
        "underlyingPrice": underlying_price,
        "underlyingSpotPrice": underlying_spot_price,
        "underlyingSpotIsLive": underlying_spot_is_live,
        "underlyingChange": underlying_change,
        "inTheMoney": in_the_money,
        "positionDelta":
            delta * qty * multiplier
            if delta is not None else None,
        "positionTheta":
            theta * qty * multiplier
            if theta is not None else None,
        "premiumPrice": premium_price,
        "premiumTrace": premium_trace,
        # Report premium from the cash-flow perspective. DeGiro/IBKR
        # quantities are positive for long positions and negative for short
        # positions, so the cash-flow sign is the inverse of qty: long
        # premium paid is negative and short premium received is positive.
        "positionPremium":
            -premium_price * qty * premium_multiplier
            if premium_price is not None else None
    }


def current_premium_details(ticker, underlying_price, strike, right):

    try:
        market_price = ticker.marketPrice()
    except Exception:
        market_price = None

    if not (
        isinstance(market_price, (int, float))
        and math.isfinite(market_price)
        and market_price >= 0
    ):
        bid = getattr(ticker, "bid", None)
        ask = getattr(ticker, "ask", None)
        if (
            isinstance(bid, (int, float))
            and math.isfinite(bid)
            and bid >= 0
            and isinstance(ask, (int, float))
            and math.isfinite(ask)
            and ask >= 0
        ):
            market_price = (bid + ask) / 2
        else:
            for value in (
                getattr(ticker, "last", None),
                getattr(ticker, "close", None)
            ):
                if (
                    isinstance(value, (int, float))
                    and math.isfinite(value)
                    and value >= 0
                ):
                    market_price = value
                    break

    if not (
        isinstance(market_price, (int, float))
        and math.isfinite(market_price)
    ):
        return {
            "marketPrice": None,
            "underlyingPrice": underlying_price,
            "strike": strike,
            "right": right,
            "intrinsic": None,
            "extrinsic": None,
            "quoteUnit": "unknown"
        }

    intrinsic_value = None
    extrinsic_value = market_price

    if (
        isinstance(underlying_price, (int, float))
        and math.isfinite(underlying_price)
    ):
        intrinsic_value = max(
            underlying_price - strike
            if right == "C"
            else strike - underlying_price,
            0
        )
        extrinsic_value = max(market_price - intrinsic_value, 0)

    return {
        "marketPrice": market_price,
        "underlyingPrice": underlying_price,
        "strike": strike,
        "right": right,
        "intrinsic": intrinsic_value,
        "extrinsic": extrinsic_value,
        "quoteUnit": "IBKR ticker.marketPrice()"
    }


def current_premium_price(ticker, underlying_price, strike, right):
    """Return only the extrinsic premium for callers that need a scalar."""
    return current_premium_details(
        ticker, underlying_price, strike, right
    )["extrinsic"]


def greeks_are_ready(greeks):

    return (
        greeks is not None
        and isinstance(greeks.delta, (int, float))
        and math.isfinite(greeks.delta)
        and isinstance(greeks.theta, (int, float))
        and math.isfinite(greeks.theta)
    )


def finite_or_none(value):
    # ib_insync uses NaN for missing ticker fields. JSON clients require null.
    return value if value is not None and math.isfinite(value) else None


def request_option_tickers(items):
    tickers = {}
    try:
        for item in items:
            tickers[item["key"]] = ib.reqMktData(item["contract"], "", False, False)
        if tickers:
            # Quote fields used for premium can arrive after the model Greeks.
            ib.sleep(4)
    finally:
        for item in items:
            if item["key"] in tickers:
                ib.cancelMktData(item["contract"])
    return tickers


def request_underlying_quotes(underlyings):
    """Fetch a current underlying quote plus the previous daily close.

    Option model Greeks expose ``undPrice``, but that value follows the
    market-data mode used for the option subscription and can be delayed.
    Request the stock quote explicitly in live mode for the strike/spot bar.
    """
    contracts = {
        underlying: Stock(
            UNDERLYINGS[underlying]["symbol"],
            "SMART",
            "EUR",
            primaryExchange="AEB"
        )
        for underlying in underlyings
        if underlying in UNDERLYINGS
    }
    if not contracts:
        return {}

    try:
        qualified = ib.qualifyContracts(*contracts.values())
        valid_contracts = {
            underlying: contract
            for underlying, contract in zip(contracts, qualified)
            if getattr(contract, "conId", 0)
        }
        ib.reqMarketDataType(1)
        tickers = {
            underlying: ib.reqMktData(contract, "104,106", False, False)
            for underlying, contract in valid_contracts.items()
        }
        if tickers:
            ib.sleep(2)

        def quote_price(ticker):
            try:
                price = ticker.marketPrice()
            except Exception:
                price = None
            return (
                float(price)
                if isinstance(price, (int, float))
                and math.isfinite(price)
                and price > 0
                else None
            )

        def ticker_has_data(ticker):
            if ticker is None or getattr(ticker, "modelGreeks", None) is not None:
                return ticker is not None
            return any(
                isinstance(getattr(ticker, field, None), (int, float))
                and math.isfinite(getattr(ticker, field))
                for field in ("bid", "ask", "last", "close")
            )

        spot_prices = {
            underlying: quote_price(ticker)
            for underlying, ticker in tickers.items()
        }

        # Keep the overlay usable for accounts without live market-data
        # permissions, while marking the returned quote as delayed.
        if any(price is None for price in spot_prices.values()):
            for underlying, contract in valid_contracts.items():
                if ticker_has_data(tickers.get(underlying)):
                    ib.cancelMktData(contract)
            ib.reqMarketDataType(3)
            tickers = {
                underlying: ib.reqMktData(contract, "104,106", False, False)
                for underlying, contract in valid_contracts.items()
            }
            if tickers:
                ib.sleep(2)
            spot_prices = {
                underlying: quote_price(ticker)
                for underlying, ticker in tickers.items()
            }

        quotes = {}
        for underlying, contract in zip(contracts, qualified):
            if not getattr(contract, "conId", 0):
                continue
            bars = ib.reqHistoricalData(
                contract,
                endDateTime="",
                durationStr="5 D",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=False,
                formatDate=1,
                keepUpToDate=False
            )
            closes = [
                float(bar.close)
                for bar in bars
                if isinstance(getattr(bar, "close", None), (int, float))
                and math.isfinite(float(bar.close))
            ]
            quotes[underlying] = {
                "spotPrice": spot_prices.get(underlying),
                "spotIsLive": getattr(tickers.get(underlying), "marketDataType", None) == 1,
                "previousClose": closes[-2] if len(closes) >= 2 else (closes[-1] if closes else None),
                "historicalVolatility": finite_or_none(
                    getattr(tickers.get(underlying), "histVolatility", None)
                ),
                "impliedVolatility": finite_or_none(
                    getattr(tickers.get(underlying), "impliedVolatility", None)
                )
            }
        for underlying, contract in valid_contracts.items():
            if ticker_has_data(tickers.get(underlying)):
                ib.cancelMktData(contract)
        # reqMarketDataType is session-wide.  The option subscriptions below
        # rely on delayed data when live option permissions are unavailable.
        ib.reqMarketDataType(3)
        return quotes
    except Exception as error:
        ib.reqMarketDataType(3)
        print(f"Unable to fetch underlying quotes: {error}")
        return {}


def add_theta_summary(results):

    theta_by_ticker = defaultdict(float)
    portfolio_theta = 0.0

    for result in results:

        underlying = result.get("underlying")
        position_theta = result.get("positionTheta")

        if underlying is None or position_theta is None:
            continue

        theta_by_ticker[underlying] += position_theta
        portfolio_theta += position_theta

    theta_by_ticker = dict(sorted(theta_by_ticker.items()))

    for result in results:

        result["portfolioTheta"] = portfolio_theta
        result["thetaByTicker"] = theta_by_ticker

    return results


# -----------------------------------------------------------------------------
# ROUTES
# -----------------------------------------------------------------------------

@app.route("/health")
def health():

    return jsonify({
        "connected": ib.isConnected()
    })


@app.route("/greeks", methods=["POST"])
def greeks():

    connect_ib()

    positions = request.get_json(force=True)

    underlying_quotes = request_underlying_quotes({
        pos.get("underlying") for pos in positions
    })

    results = []
    pending_by_key = {}

    for pos in positions:

        row_id = pos.get("rowId")

        underlying = pos["underlying"]

        if underlying not in UNDERLYINGS:

            results.append({
                "rowId": row_id,
                "error": f"Unknown underlying {underlying}"
            })

            continue

        info = UNDERLYINGS[underlying]

        symbol = info["symbol"]
        trading_class = info["tradingClass"]
        exchange = info["exchange"]
        multiplier = info["multiplier"]
        premium_multiplier = info["premiumMultiplier"]

        expiry = pos["expiry"]
        strike = float(pos["strike"])
        right = pos["right"]
        qty = int(pos.get("qty", 1))

        key = cache_key(
            underlying,
            expiry,
            strike,
            right
        )

        if key in cache:

            c = cache[key]
            age = time.time() - c["timestamp"]

            if (
                age < CACHE_SECONDS
                and c.get("delta") is not None
                and c.get("theta") is not None
            ):
                # Cached positions are emitted once in the final ordered
                # response below. Do not append them here as well.
                continue

        pending_by_key.setdefault(key, {
            "key": key,
            "underlying": underlying,
            "symbol": symbol,
            "tradingClass": trading_class,
            "exchange": exchange,
            "multiplier": multiplier,
            "premiumMultiplier": premium_multiplier,
            "expiry": expiry,
            "strike": strike,
            "right": right,
            "contract": build_contract(
                symbol,
                trading_class,
                exchange,
                expiry,
                strike,
                right
            )
        })

    if pending_by_key:
        print(f"Batch qualifying {len(pending_by_key)} uncached option contracts...")
        pending_items = list(pending_by_key.values())
        ib.qualifyContracts(*(item["contract"] for item in pending_items))

        valid_items = []
        # Qualification updates the original objects and omits failures from
        # its return list, so keep each contract attached to its original row.
        for item in pending_items:
            if not item["contract"].conId:
                item["error"] = "Contract not found"
                continue
            valid_items.append(item)

        print(f"Requesting Greeks for {len(valid_items)} contracts concurrently...")
        tickers = request_option_tickers(valid_items)
        missing = [
            item for item in valid_items
            if not greeks_are_ready(tickers[item["key"]].modelGreeks)
        ]
        if missing:
            print(f"Retrying {len(missing)} contracts with delayed-frozen market data...")
            ib.reqMarketDataType(4)
            try:
                tickers.update(request_option_tickers(missing))
            finally:
                ib.reqMarketDataType(3)

        for item in valid_items:
            ticker = tickers[item["key"]]
            g = ticker.modelGreeks
            if not greeks_are_ready(g):
                item["error"] = "IBKR model Greeks unavailable"
                print(f"{item['key']}: {item['error']}")
                continue
            delta = g.delta
            theta = g.theta
            gamma = finite_or_none(g.gamma)
            vega = finite_or_none(g.vega)
            implied_volatility = finite_or_none(g.impliedVol)
            underlying_price = finite_or_none(g.undPrice)

            premium_trace = current_premium_details(
                ticker,
                underlying_price,
                item["strike"],
                item["right"]
            )
            premium_price = premium_trace["extrinsic"]

            in_the_money = None
            if underlying_price is not None:
                in_the_money = (
                    underlying_price > item["strike"]
                    if item["right"] == "C"
                    else underlying_price < item["strike"]
                )

            cache[item["key"]] = {
                "timestamp": time.time(),
                "multiplier": item["multiplier"],
                "premiumMultiplier": item["premiumMultiplier"],
                "delta": delta,
                "theta": theta,
                "gamma": gamma,
                "vega": vega,
                "impliedVolatility": implied_volatility,
                "underlyingPrice": underlying_price,
                "inTheMoney": in_the_money,
                "premiumPrice": premium_price,
                "premiumTrace": premium_trace
            }

    # Build responses in the same order as the submitted portfolio positions.
    for pos in positions:
        row_id = pos.get("rowId")
        underlying = pos.get("underlying")
        if underlying not in UNDERLYINGS:
            continue
        info = UNDERLYINGS[underlying]
        expiry = pos["expiry"]
        strike = float(pos["strike"])
        right = pos["right"]
        qty = int(pos.get("qty", 1))
        key = cache_key(underlying, expiry, strike, right)

        if key in cache:
            c = cache[key]
            underlying_price = c.get("underlyingPrice")
            underlying_quote = underlying_quotes.get(underlying, {})
            spot_price = underlying_quote.get("spotPrice")
            previous_close = underlying_quote.get("previousClose")
            change_price = spot_price if spot_price is not None else underlying_price
            underlying_change = (
                change_price - previous_close
                if change_price is not None and previous_close is not None
                else None
            )
            results.append(build_result(
                row_id, key, underlying, c["multiplier"],
                c.get("premiumMultiplier", info["premiumMultiplier"]),
                c["delta"],
                c["theta"], c["gamma"], c["vega"],
                c.get("impliedVolatility"),
                underlying_quotes.get(underlying, {}).get("impliedVolatility"),
                underlying_quotes.get(underlying, {}).get("historicalVolatility"),
                underlying_price,
                spot_price,
                underlying_quote.get("spotIsLive", False),
                underlying_change,
                c.get("inTheMoney"), qty,
                c.get("premiumPrice"), c.get("premiumTrace")
            ))
        elif key in pending_by_key and pending_by_key[key].get("error"):
            results.append({"rowId": row_id, "key": key, "error": pending_by_key[key]["error"]})

    return jsonify(add_theta_summary(results))


# -----------------------------------------------------------------------------
# MAIN
# -----------------------------------------------------------------------------

if __name__ == "__main__":

    connect_ib()

    app.run(
        host="0.0.0.0",
        port=5000,
        debug=False,
        threaded=False
    )
