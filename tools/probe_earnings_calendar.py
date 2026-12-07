"""
探「下一次财报日期」的数据源。

为什么要专门探：SEC 只记录**已经提交**的报告（10-Q / 10-K / 20-F 的 submission
date），它**没有未来日期**。「下一次财报什么时候出」是各财经站自己**预告**的字段。
如果不确认能不能拿到真数据就想当然回答，等于让 agent 编日期 ——
这正是这个项目一直在防的「假数据」。

跑法：./.venv/Scripts/python.exe tools/probe_earnings_calendar.py NVDA
"""

from __future__ import annotations

import json
import sys
import time

import requests

TICKER = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()
PROXY = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}


def try_url(name: str, url: str, headers: dict | None = None,
            use_proxy: bool = False, note: str = "") -> None:
    print("=" * 74)
    print(f"【{name}】{('（走代理）' if use_proxy else '')} {note}")
    print(f"  {url[:150]}")
    t0 = time.time()
    try:
        r = requests.get(
            url, headers={**UA, **(headers or {})}, timeout=15,
            proxies=PROXY if use_proxy else None,
        )
        print(f"  HTTP {r.status_code}  {len(r.content)}B  {time.time() - t0:.2f}s")
        body = r.text.strip()
        print("  --- 前 700 字符 ---")
        print("  " + body[:700].replace("\n", "\n  "))
    except Exception as exc:
        print(f"  ❌ {type(exc).__name__}: {exc}")


def main() -> None:
    t = TICKER

    # 1) 东财：美股财报日历（本机直连，海外 IP 有时被拒）
    try_url(
        "东财 美股财报日历",
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_USFCFC_CALENDAR&columns=ALL&pageSize=5&sortColumns=REPORT_DATE"
        "&sortTypes=-1&source=WEB&client=WEB",
        note="猜的 reportName，可能不存在",
    )

    # 2) 东财：个股快照里是否带财报日期字段
    try_url(
        "东财 个股快照（找财报日字段）",
        f"https://push2.eastmoney.com/api/qt/stock/get?secid=105.{t}"
        "&fields=f57,f58,f84,f85,f116,f117,f162,f167,f168,f173,f221,f222",
        note="f221/f222 在 A 股是公告日期字段，美股不一定有",
    )

    # 3) 新浪：美股财报预告
    try_url(
        "新浪 美股财报日历",
        "https://vip.stock.finance.sina.com.cn/q/view/vUS_EarningCalendar.php",
        note="页面型，看有没有表格",
    )

    # 4) Nasdaq 官方日历（海外，走代理）
    try_url(
        "Nasdaq 财报日历",
        f"https://api.nasdaq.com/api/calendar/earnings?date={time.strftime('%Y-%m-%d')}",
        headers={"Accept": "application/json, text/plain, */*",
                 "Origin": "https://www.nasdaq.com",
                 "Referer": "https://www.nasdaq.com/"},
        use_proxy=True,
    )

    # 5) Nasdaq 个股财报日（海外，走代理）
    try_url(
        "Nasdaq 个股财报日",
        f"https://api.nasdaq.com/api/company/{t}/earnings-surprise",
        headers={"Accept": "application/json, text/plain, */*",
                 "Origin": "https://www.nasdaq.com",
                 "Referer": f"https://www.nasdaq.com/market-activity/stocks/{t.lower()}/earnings"},
        use_proxy=True,
    )

    # 6) Yahoo quoteSummary（海外，走代理）
    try_url(
        "Yahoo quoteSummary 日历",
        "https://query2.finance.yahoo.com/v10/finance/quoteSummary/"
        f"{t}?modules=calendarEvents,earningsHistory,price",
        use_proxy=True,
    )

    print("=" * 74)
    print(f"抓取时刻(北京): {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(json.dumps({"ticker": t}, ensure_ascii=False))


if __name__ == "__main__":
    main()
