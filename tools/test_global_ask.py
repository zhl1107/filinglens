"""Offline regression tests for independent, cross-company question answering."""
from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import agent, stock_tools
from core.question_scope import earnings_range


def empty_search(*args, **kwargs):
    return {"ok": True, "data": {"results": []}}


def fake_call(name, args):
    return {"tool": name, "args": args, "ok": True, "source": "test fixture",
            "as_of": "2026-10-19T12:00:00+08:00", "data": {}, "note": "",
            "text": f"{args.get('ticker', '全市场')} / {name}"}


class GlobalQuestionTests(unittest.TestCase):
    def setUp(self):
        self.search = patch.object(stock_tools, "search_symbols", side_effect=empty_search).start()
        self.addCleanup(patch.stopall)

    def test_month_question_is_not_hijacked_by_chart(self):
        with patch.object(agent, "question_today", return_value=date(2026, 10, 19)), patch("core.question_scope.question_today", return_value=date(2026, 10, 19)):
            plan = agent.build_plan("十月份有什么公司出财报", view_ticker="NVDA")
        self.assertIsNone(plan["ticker"])
        self.assertEqual(plan["tools"], [("get_earnings_calendar", {"start": "2026-10-01", "end": "2026-10-31", "tickers": []})])
        self.search.assert_not_called()

    def test_question_company_wins_and_missing_company_does_not_guess(self):
        self.assertEqual(agent.build_plan("苹果现在多少钱", "NVDA")["tools"], [("get_quote", {"ticker": "AAPL"})])
        self.assertTrue(agent.build_plan("现在多少钱", "NVDA")["need_ticker"])
        self.assertEqual(agent.detect_ticker("现在多少钱", "NVDA", allow_search=False)["ticker"], None)

    def test_multiple_companies_query_the_same_fact(self):
        plan = agent.build_plan("苹果和微软的营收分别是多少", "NVDA")
        self.assertEqual(plan["tickers"], ["AAPL", "MSFT"])
        self.assertEqual(plan["tools"], [("get_financials", {"ticker": "AAPL"}), ("get_financials", {"ticker": "MSFT"})])
        with patch.object(agent, "call", side_effect=fake_call):
            answer = agent.run_rule_engine("苹果和微软的营收分别是多少", "NVDA")
        self.assertIn("【AAPL】", answer["answer"])
        self.assertIn("【MSFT】", answer["answer"])
        self.assertNotIn("NVDA", answer["answer"])

    def test_news_financials_and_analysts_route_without_selection(self):
        for question, tool, ticker in [("特斯拉最近有什么新闻", "get_news", "TSLA"),
                                       ("微软净利润", "get_financials", "MSFT"),
                                       ("苹果分析师评级", "get_analyst_view", "AAPL")]:
            with self.subTest(question=question):
                self.assertIn((tool, {"ticker": ticker}), agent.build_plan(question)["tools"])

    def test_unknown_company_name_is_searched_without_question_words(self):
        self.search.side_effect = lambda name, **kwargs: {"data": {"results": [{"ticker": "DD", "cn_name": "杜邦", "name": "DuPont"}]}} if name == "杜邦" else empty_search()
        self.assertEqual(agent.build_plan("杜邦的营收是多少", "NVDA")["tools"], [("get_financials", {"ticker": "DD"})])
        self.assertEqual(self.search.call_args.args[0], "杜邦")

    def test_lowercase_ticker_is_resolved_by_symbol_search(self):
        self.search.return_value = {"data": {"results": [{"ticker": "AAPL", "name": "Apple"}]}}
        self.search.side_effect = None
        self.assertEqual(agent.build_plan("aapl股价")["ticker"], "AAPL")

    def test_ambiguous_names_ask_instead_of_using_chart_or_first_match(self):
        self.search.side_effect = lambda *args, **kwargs: {"data": {"results": [{"ticker": "AA", "name": "测试公司甲"}, {"ticker": "BB", "name": "测试公司乙"}]}}
        plan = agent.build_plan("测试公司股价多少", "NVDA")
        self.assertFalse(plan["tools"])
        self.assertIn("没有唯一识别", plan["message"])

    def test_unknown_second_company_is_not_silently_omitted(self):
        plan = agent.build_plan("苹果和不存在公司营收")
        self.assertFalse(plan["tools"])
        self.assertIn("没有唯一识别", plan["message"])

    def test_symbol_search_failure_does_not_silently_drop_a_company(self):
        self.search.side_effect = ConnectionError("fixture unavailable")
        plan = agent.build_plan("苹果和杜邦营收")
        self.assertFalse(plan["tools"])
        self.assertIn("杜邦", plan["message"])

    def test_period_and_question_words_are_not_company_names(self):
        plan = agent.build_plan("NVDA 近半年表现")
        self.assertEqual(plan["tools"], [("get_price_range", {"ticker": "NVDA", "period": "6m"})])
        self.search.assert_not_called()

    def test_english_aliases_and_long_chinese_names(self):
        self.assertEqual(agent.build_plan("when does Apple report earnings")["ticker"], "AAPL")
        self.assertEqual(agent.build_plan("摩根士丹利股价")["ticker"], "MS")
        self.assertEqual(agent.build_plan("BRK-B 股价")["ticker"], "BRK.B")
        self.assertEqual(agent.build_plan("$T 股价")["ticker"], "T")

    def test_concepts_are_not_stock_codes(self):
        for question in ["20-F 是什么", "10-K 和 10-Q 的区别", "PE 是什么意思", "ETF 是什么"]:
            with self.subTest(question=question):
                plan = agent.build_plan(question, "NVDA")
                self.assertIsNone(plan["ticker"])
                self.assertEqual(plan["tools"][0][0], "search_kb")

    def test_company_scoped_calendar_and_invalid_date(self):
        plan = agent.build_plan("2026年十月份苹果和微软有哪些财报")
        self.assertEqual(plan["tools"][0][0], "get_earnings_calendar")
        self.assertEqual(plan["tools"][0][1]["tickers"], ["AAPL", "MSFT"])
        self.assertIn("日期无效", agent.build_plan("13月份哪些公司出财报")["message"])

    def test_dates_use_shanghai_current_year_and_year_rollover(self):
        today = date(2026, 10, 19)
        self.assertEqual(earnings_range("十月份", today), (date(2026, 10, 1), date(2026, 10, 31)))
        self.assertEqual(earnings_range("2024年二月份", today)[1], date(2024, 2, 29))
        self.assertEqual(earnings_range("下月", date(2026, 12, 25))[0], date(2027, 1, 1))
        self.assertEqual(earnings_range("下周", today), (date(2026, 10, 26), date(2026, 11, 1)))
        self.assertEqual(earnings_range("2026-10-21到2026-10-22", today), (date(2026, 10, 21), date(2026, 10, 22)))

    def test_unknown_question_never_turns_into_price(self):
        plan = agent.build_plan("NVDA 的 CEO 是谁")
        self.assertFalse(plan["tools"])
        self.assertIn("尚不能直接回答", plan["message"])

    def test_advice_materials_still_have_four_dimensions(self):
        plan = agent.build_plan("NVDA 可以买吗", "AAPL")
        self.assertEqual([name for name, _ in plan["tools"]], ["get_quote", "get_financials", "get_analyst_view", "get_filing_changes"])
        self.assertTrue(agent.build_plan("这只股票可以买吗", "NVDA")["need_ticker"])

    def test_public_api_ignores_legacy_page_ticker(self):
        from app import app
        with app.test_client() as client, patch.object(agent, "call", side_effect=fake_call), patch.object(agent.llm_client, "is_available", return_value=False):
            result = client.post("/api/ask", json={"q": "苹果和微软的营收", "ticker": "NVDA", "rule": True}).get_json()
            self.assertEqual(result["tickers"], ["AAPL", "MSFT"])
            self.assertEqual(result["scope"], "global")
            self.assertNotIn("NVDA", result["answer"])
            result = client.post("/api/ask", json={"q": "现在多少钱", "ticker": "NVDA", "rule": True}).get_json()
            self.assertFalse(result["calls"])

    def test_llm_does_not_receive_chart_and_reports_actual_queried_ticker(self):
        messages = [{"tool_calls": [{"id": "one", "function": {"name": "get_quote", "arguments": '{"ticker":"AAPL"}'}}]}, {"content": "测试报价来自工具"}]
        with patch.object(agent.llm_client, "is_available", return_value=True), patch.object(agent.llm_client, "chat_tools", side_effect=messages) as model, patch.object(agent, "call", side_effect=fake_call):
            result = agent.run_llm_engine("苹果股价", view_ticker="NVDA")
            self.assertEqual(result["ticker"], "AAPL")
            self.assertNotIn("NVDA", str(model.call_args.args[0]))


class CalendarToolTests(unittest.TestCase):
    def test_calendar_aggregates_companies_and_reports_truncation_and_failures(self):
        def day(d):
            return ([{"symbol": "AAPL", "name": "Apple", "time": "time-after-hours"},
                     {"symbol": "MSFT", "name": "Microsoft"}], True) if d.day == 21 else ([], False)
        with patch.object(stock_tools, "_calendar_day_result", side_effect=day):
            result = stock_tools.get_earnings_calendar("2026-10-21", "2026-10-22", limit=1)
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["total"], 2)
        self.assertEqual(result["data"]["shown"], 1)
        self.assertEqual(result["data"]["failed_dates"], ["2026-10-22"])
        self.assertFalse(result["data"]["complete"])
        self.assertTrue(result["data"]["truncated"])
        self.assertIn("不完整", result["note"])

    def test_company_filter_and_share_class_normalization(self):
        with patch.object(stock_tools, "_calendar_day_result", return_value=([{"symbol": "BRK-B"}, {"symbol": "MSFT"}], True)):
            result = stock_tools.get_earnings_calendar("2026-10-21", "2026-10-21", tickers=["BRK.B"])
        self.assertEqual([row["ticker"] for row in result["data"]["items"]], ["BRK-B"])

    def test_unavailable_source_is_not_claimed_to_be_empty(self):
        with patch.object(stock_tools, "_calendar_day_result", return_value=([], False)):
            result = stock_tools.get_earnings_calendar("2026-10-21", "2026-10-21")
        self.assertFalse(result["ok"])
        self.assertIn("不代表", result["text"])

    def test_failed_calendar_days_are_not_cached_as_successful_empty_days(self):
        target = date(2040, 1, 1)
        stock_tools._CAL_CACHE.pop(target.isoformat(), None)
        with patch.object(stock_tools, "_nasdaq_get", return_value=None):
            self.assertEqual(stock_tools._calendar_day_result(target), ([], False))
        self.assertNotIn(target.isoformat(), stock_tools._CAL_CACHE)
        with patch.object(stock_tools, "_nasdaq_get", return_value={"data": None, "status": {"rCode": 200}}):
            self.assertEqual(stock_tools._calendar_day_result(target), ([], True))
        stock_tools._CAL_CACHE.pop(target.isoformat(), None)

    def test_calendar_request_is_bounded_and_tool_is_registered(self):
        result = stock_tools.get_earnings_calendar("2026-01-01", "2026-12-31")
        self.assertFalse(result["ok"])
        self.assertEqual({spec["function"]["name"] for spec in stock_tools.TOOL_SPECS}, set(stock_tools.TOOL_IMPL))


if __name__ == "__main__":
    unittest.main(verbosity=2)
