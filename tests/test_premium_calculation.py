import json
import unittest
from time import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import greeks_service
from greeks_service import UNDERLYINGS, build_result, current_premium_price


class FakeTicker:
    def __init__(self, market_price):
        self._market_price = market_price
        self.bid = None
        self.ask = None
        self.last = None
        self.close = None

    def marketPrice(self):
        return self._market_price


class PremiumCalculationTests(unittest.TestCase):
    def test_ady_premium_quote_is_not_scaled_twice(self):
        self.assertEqual(UNDERLYINGS["ADY"]["multiplier"], 10)
        self.assertEqual(UNDERLYINGS["ADY"]["premiumMultiplier"], 10)

    def test_ady_cached_position_uses_configured_premium_multiplier(self):
        position = {
            "rowId": "ady",
            "underlying": "ADY",
            "expiry": "20270115",
            "strike": 880.0,
            "right": "C",
            "qty": -10,
        }
        key = greeks_service.cache_key("ADY", "20270115", 880.0, "C")
        cached = {
            key: {
                "timestamp": time(),
                "multiplier": 10,
                "delta": 0.25,
                "theta": -0.5,
                "gamma": None,
                "vega": None,
                "premiumPrice": 2.5,
            }
        }
        with (
            patch.object(greeks_service, "cache", cached),
            patch.object(greeks_service, "connect_ib"),
            patch.object(greeks_service, "request_underlying_quotes", return_value={}),
        ):
            response = greeks_service.app.test_client().post("/greeks", json=[position])
        self.assertEqual(response.status_code, 200)
        result, = response.get_json()
        self.assertEqual(result["positionDelta"], -25.0)
        self.assertEqual(result["positionTheta"], 50.0)
        self.assertEqual(result["positionPremium"], 250.0)

    def test_missing_ibkr_fields_are_valid_json(self):
        position = {
            "rowId": "ady",
            "underlying": "ADY",
            "expiry": "20270115",
            "strike": 880.0,
            "right": "C",
        }
        stock_ticker = greeks_service.Ticker(last=847.70)
        option_ticker = greeks_service.Ticker(
            last=13.975,
            modelGreeks=SimpleNamespace(
                delta=0.35, theta=-0.59, gamma=float("nan"), vega=0.76,
                impliedVol=0.33, undPrice=848.02,
            ),
        )
        fake_ib = Mock()

        def qualify(*contracts):
            for contract in contracts:
                contract.conId = 1
            return list(contracts)

        fake_ib.qualifyContracts.side_effect = qualify
        fake_ib.reqMktData.side_effect = [stock_ticker, option_ticker]
        fake_ib.reqHistoricalData.return_value = []
        with (
            patch.object(greeks_service, "ib", fake_ib),
            patch.object(greeks_service, "cache", {}),
            patch.object(greeks_service, "connect_ib"),
        ):
            response = greeks_service.app.test_client().post("/greeks", json=[position])

        self.assertEqual(response.status_code, 200)
        result, = json.loads(response.data, parse_constant=self.fail)
        self.assertEqual(result["delta"], 0.35)
        self.assertEqual(result["theta"], -0.59)
        self.assertIsNone(result["gamma"])
        self.assertIsNone(result["historicalVolatility"])
        self.assertIsNone(result["underlyingImpliedVolatility"])

    def test_long_position_is_premium_paid(self):
        result = build_result(
            "row", "key", "ADY", 10, 10,
            0.1, -0.2, None, None, 100, False, 10, 2.5
        )
        self.assertEqual(result["positionPremium"], -250.0)

    def test_short_position_is_premium_received(self):
        result = build_result(
            "row", "key", "ADY", 10, 10,
            0.1, -0.2, None, None, 100, False, -10, 2.5
        )
        self.assertEqual(result["positionPremium"], 250.0)

    def test_itm_call_returns_extrinsic_value_only(self):
        price = current_premium_price(FakeTicker(32.55), 850, 840, "C")
        self.assertAlmostEqual(price, 22.55)

    def test_itm_put_returns_extrinsic_value_only(self):
        price = current_premium_price(FakeTicker(32.55), 830, 840, "P")
        self.assertAlmostEqual(price, 22.55)


if __name__ == "__main__":
    unittest.main()
