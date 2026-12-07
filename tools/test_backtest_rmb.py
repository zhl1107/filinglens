"""Offline regressions for equal RMB principal across stock markets."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import backtest as bt


def sample(code):
    ticker, market = bt.normalize_code(code)
    prices = [100.0, 110.0, 120.0] if market == "us" else [10.0, 11.0, 12.0]
    name = {"AVGO": "博通", "sz000651": "格力电器", "NVDA": "英伟达"}.get(ticker, ticker)
    return {
        "ok": True, "ticker": ticker, "market": market, "name": name,
        "label": f"{name}（{ticker}）", "dates": ["2026-01-02", "2026-02-02", "2026-03-02"],
        "closes": prices, "start": "2026-01-02", "end": "2026-03-02",
        "warnings": [], "gaps": [], "source": "offline test",
    }


class RmbBacktestTests(unittest.TestCase):
    def setUp(self):
        self.loader = patch.object(bt, "load_series", side_effect=sample)
        self.loader.start()
        self.addCleanup(self.loader.stop)

    def test_lump_sum_starts_at_same_rmb_amount_for_each_market(self):
        for code in ["AVGO", "sz000651"]:
            with self.subTest(code=code):
                result = bt.run_one(code, 10000, "2026-01", "2026-03", usd_cny=6.68)
                self.assertTrue(result["ok"])
                self.assertEqual(result["currency"], "CNY")
                self.assertEqual(result["invested"], 10000)
                self.assertEqual(result["bookValue"][0], 10000)
                self.assertEqual(result["value"], 12000)
                self.assertEqual(result["profit"], 2000)
                self.assertEqual(result["bookValue"][-1], result["value"])
                self.assertEqual(result["buys"][0]["amount"], 10000)

    def test_monthly_contributions_and_ledger_stay_in_rmb(self):
        result = bt.run_one("AVGO", 10000, "2026-01", "2026-03", "dca", usd_cny=6.68)
        self.assertEqual(result["invested"], 30000)
        self.assertEqual(result["investedSeries"], [10000, 20000, 30000])
        self.assertEqual(result["bookValue"][0], 10000)
        self.assertEqual(result["value"], 32909.09)
        self.assertEqual(result["dca_ledger"][-1]["value"], result["value"])
        self.assertEqual(result["cny_view"]["value"], result["value"])
        self.assertEqual(result["buys"][0]["price"], 668)

    def test_compare_all_market_combinations_use_equal_rmb_principal(self):
        with patch.object(bt, "_usd_cny", return_value={"ok": True, "usd_cny": 6.68}):
            for codes in [["AVGO", "sz000651"], ["AVGO", "NVDA"], ["sz000651", "sh600519"]]:
                with self.subTest(codes=codes):
                    result = bt.compare(codes, 10000, "2026-01", "2026-03")
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["display_currency"], "CNY")
                    for row in result["rows"]:
                        self.assertEqual(row["currency"], "CNY")
                        self.assertEqual(row["invested"], 10000)
                    for series in result["series"]:
                        self.assertEqual(series["bookValue"][0], 10000)
                        self.assertEqual(series["bookValue"][-1], series["value"])
                        self.assertEqual(series["currency"], "CNY")
                        self.assertEqual(len(series["bookValue"]), len(series["dates"]))

    def test_us_single_fetches_rate_and_never_converts_principal_twice(self):
        with patch.object(bt, "_usd_cny", return_value={"ok": True, "usd_cny": 6.68}) as fx:
            result = bt.run_one("AVGO", 10000, "2026-01", "2026-03")
        fx.assert_called_once()
        self.assertEqual(result["invested"], 10000)
        self.assertEqual(result["cny_view"]["value"], 12000)

    def test_unavailable_or_invalid_fx_does_not_silently_use_dollars(self):
        for rate in [0, -1, float("nan"), float("inf")]:
            with self.subTest(rate=rate):
                result = bt.run_one("AVGO", 10000, "2026-01", "2026-03", usd_cny=rate)
                self.assertFalse(result["ok"])
                self.assertIn("汇率", result["error"])
        with patch.object(bt, "_usd_cny", return_value={"ok": False}):
            self.assertFalse(bt.run_one("AVGO", 10000, "2026-01", "2026-03")["ok"])
            self.assertFalse(bt.compare(["AVGO", "sz000651"], 10000, "2026-01", "2026-03")["ok"])
            self.assertTrue(bt.compare(["sh600519", "sz000651"], 10000, "2026-01", "2026-03")["ok"])


if __name__ == "__main__":
    unittest.main()
