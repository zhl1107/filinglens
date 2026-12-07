"""
追探：Nasdaq 有没有「下一次财报日期」这个字段。

上面那轮已经确认两个可用的：
  · api/calendar/earnings?date=YYYY-MM-DD   → 指定日期**当天**有哪些公司发财报
  · api/company/<代码>/earnings-surprise    → 该公司**过去**几次实际发布日 + EPS 超预期
第二个全是历史，第一个能不能查到**未来**的日期，是这一轮要回答的问题。

跑法：./.venv/Scripts/python.exe tools/probe_next_earnings.py NVDA
"""

from __future__ import annotations

import sys
import time
from datetime import date, timedelta

import requests

TICKER = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()
PROXY = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
HEAD = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.nasdaq.com",
    "Referer": f"https://www.nasdaq.com/market-activity/stocks/{TICKER.lower()}/earnings",
}


def get(url: str, tag: str, show: int = 600) -> object | None:
    try:
        r = requests.get(url, headers=HEAD, timeout=15, proxies=PROXY)
        body = r.text.strip()
        print(f"  [{tag}] HTTP {r.status_code} {len(r.content)}B")
        print("    " + body[:show].replace("\n", "\n    "))
        if r.status_code == 200:
            try:
                return r.json()
            except Exception:
                return None
    except Exception as exc:
        print(f"  [{tag}] ❌ {type(exc).__name__}: {exc}")
    return None


def main() -> None:
    t = TICKER
    print("=" * 74)
    print("【A】个股页可能带「下次财报日」的接口")
    for path, tag in [
        (f"company/{t}/earnings-forecast", "earnings-forecast"),
        (f"company/{t}/earnings-date", "earnings-date(猜)"),
        (f"company/{t}/earnings-surprise", "earnings-surprise(已知可用)"),
        (f"quote/{t}/info?assetclass=stocks", "quote/info"),
        (f"quote/{t}/summary?assetclass=stocks", "quote/summary"),
        (f"quote/{t}/historical?assetclass=stocks&limit=1", "quote/historical"),
    ]:
        print("-" * 74)
        print(f"  URL: api.nasdaq.com/api/{path}")
        get(f"https://api.nasdaq.com/api/{path}", tag)

    print("=" * 74)
    print("【B】日历能否查到未来的日期（决定「下次财报日」可不可得）")
    today = date.today()
    for delta in (0, 1, 7, 21, 45, 80):
        d = today + timedelta(days=delta)
        url = f"https://api.nasdaq.com/api/calendar/earnings?date={d.isoformat()}"
        print("-" * 74)
        print(f"  日历 {d.isoformat()}（T+{delta}）")
        data = get(url, f"calendar+{delta}", show=200)
        rows = (((data or {}).get("data") or {}).get("rows") or [])
        print(f"    → {len(rows)} 家公司")
        if rows:
            print(f"    样例: {rows[0].get('symbol')} {rows[0].get('name')} "
                  f"季末 {rows[0].get('fiscalQuarterEnding')}")
        hits = [r for r in rows if (r.get("symbol") or "").upper() == t]
        if hits:
            print(f"    ★ 命中 {t}: {hits[0]}")

    print("=" * 74)
    print(f"抓取时刻(北京): {time.strftime('%Y-%m-%d %H:%M:%S')}")


if __name__ == "__main__":
    main()
