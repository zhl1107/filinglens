"""Offline regression: current-day earnings, date rollover, source failures and API."""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import stock_tools as st
from app import app


class NextEarningsTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.dict(st._NEXT_EARN_CACHE, {}, clear=True),
            patch.object(st.market_clock, 'now_ny', return_value=datetime(2026, 10, 29, 10, tzinfo=ZoneInfo('America/New_York'))),
            patch.object(st, '_nasdaq_get', return_value={'data': {'earningsSurpriseTable': {'rows': []}}}),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def calendar(self, dates, failed=False):
        return patch.object(st, '_calendar_day_result', side_effect=lambda d: (
            [{'symbol': 'AXTI', 'time': 'time-after-hours'}] if d.isoformat() in dates else [], not failed))

    def test_today_is_not_skipped(self):
        with self.calendar({'2026-10-29'}):
            r = st.get_next_earnings('AXTI')
        self.assertEqual(r['data']['next']['date'], '2026-10-29')
        self.assertEqual(r['data']['days_until'], 0)
        self.assertEqual(r['data']['next']['when'], '盘后')

    def test_earliest_date_wins_over_later_date(self):
        with self.calendar({'2026-10-30', '2026-11-03'}):
            r = st.get_next_earnings('AXTI')
        self.assertEqual(r['data']['next']['date'], '2026-10-30')

    def test_calendar_uses_new_york_day(self):
        with patch.object(st.market_clock, 'now_ny', return_value=datetime(2026, 10, 28, 23, tzinfo=ZoneInfo('America/New_York'))), self.calendar({'2026-10-28'}):
            r = st.get_next_earnings('AXTI')
        self.assertEqual(r['data']['calendar_date'], '2026-10-28')
        self.assertEqual(r['data']['next']['date'], '2026-10-28')

    def test_cache_expires_at_calendar_day_rollover(self):
        with self.calendar({'2026-10-29', '2026-10-30'}):
            first = st.get_next_earnings('AXTI')
            self.assertFalse(first['cached'])
            self.assertTrue(st.get_next_earnings('AXTI')['cached'])
            with patch.object(st.market_clock, 'now_ny', return_value=datetime(2026, 10, 30, 1, tzinfo=ZoneInfo('America/New_York'))):
                newer = st.get_next_earnings('AXTI')
        self.assertFalse(newer['cached'])
        self.assertEqual(newer['data']['next']['date'], '2026-10-30')

    def test_source_failure_is_not_empty_or_cached(self):
        with self.calendar(set(), failed=True):
            r = st.get_next_earnings('AXTI')
        self.assertFalse(r['ok'])
        self.assertFalse(r['data']['calendar_complete'])
        self.assertNotIn('AXTI', st._NEXT_EARN_CACHE)
        self.assertIn('查询失败', r['text'])

    def test_successfully_empty_calendar_is_distinct(self):
        with self.calendar(set()):
            r = st.get_next_earnings('AXTI')
        self.assertTrue(r['ok'])
        self.assertIsNone(r['data']['next'])
        self.assertTrue(r['data']['calendar_complete'])

    def test_already_reported_today_is_not_next(self):
        history = {'data': {'earningsSurpriseTable': {'rows': [{'dateReported': '10/29/2026'}]}}}
        with patch.object(st, '_nasdaq_get', return_value=history), self.calendar({'2026-10-29', '2026-11-03'}):
            r = st.get_next_earnings('AXTI')
        self.assertEqual(r['data']['next']['date'], '2026-11-03')

    def test_api_validates_ticker_and_keeps_historical_endpoint_separate(self):
        client = app.test_client()
        with patch.object(st, 'get_next_earnings', return_value={'ok': True, 'data': {'next': {'date': '2026-10-29'}}}) as lookup:
            self.assertEqual(client.get('/api/earnings/next').status_code, 400)
            self.assertEqual(client.get('/api/earnings/next?ticker=AXTI%2Fbad').status_code, 400)
            r = client.get('/api/earnings/next?ticker=axti')
            self.assertEqual(r.status_code, 200)
            lookup.assert_called_once_with('AXTI')
            self.assertIn('no-store', r.headers['Cache-Control'])
        with patch('app.quotes.get_earnings_dates', return_value=['2026-07-30']):
            self.assertEqual(client.get('/api/earnings?ticker=AXTI').json['earnings'], ['2026-07-30'])


if __name__ == '__main__':
    unittest.main()
