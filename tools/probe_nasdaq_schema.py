"""
把 Nasdaq 三个接口的**真实字段名**打出来，供 core/stock_tools.py 照着写。

为什么要这一步：这三个接口返回的字段名（eps_forecast / fiscalQuarterEnding /
time / lastTrade 之类）之前只是凭印象记的，写进代码就会 KeyError。
先把 schema 落成事实，再写工具层。

跑法：./.venv/Scripts/python.exe tools/probe_nasdaq_schema.py NVDA
"""

from __future__ import annotations

import json
import sys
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
    "Referer": f"https://www.nasdaq.com/market-activity/stocks/{TICKER.lower()}",
}


def grab(path: str, tag: str) -> dict | None:
    url = f"https://api.nasdaq.com/api/{path}"
    print("=" * 74)
    print(f"【{tag}】{url}")
    try:
        r = requests.get(url, headers=HEAD, timeout=20, proxies=PROXY)
        print(f"  HTTP {r.status_code}  {len(r.content)}B")
        if r.status_code != 200:
            print("  " + r.text[:400])
            return None
        data = r.json()
    except Exception as exc:
        print(f"  ❌ {type(exc).__name__}: {exc}")
        return None

    body = data.get("data")
    print(f"  data 类型: {type(body).__name__}  外层键: {list(data.keys())}")
    if isinstance(body, dict):
        print(f"  data 键: {list(body.keys())}")
        rows = body.get("rows")
        if isinstance(rows, list) and rows:
            print(f"  rows: {len(rows)} 行；第 1 行字段：")
            print("   " + json.dumps(rows[0], ensure_ascii=False)[:900])
        for k, v in body.items():
            if k != "rows":
                print(f"  【{k}】= {json.dumps(v, ensure_ascii=False)[:400]}")
    elif isinstance(body, list):
        print(f"  data 是列表，{len(body)} 项；第 1 项：")
        if body:
            print("   " + json.dumps(body[0], ensure_ascii=False)[:900])
    else:
        print("  " + json.dumps(body, ensure_ascii=False)[:600])

    # 顺手扫一遍全 JSON 里出现的所有 key 名，避免漏字段
    keys: set[str] = set()

    def walk(o):
        if isinstance(o, dict):
            keys.update(o.keys())
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    print(f"  ---- 全部键名（{len(keys)} 个）----")
    print("   " + ", ".join(sorted(keys)))
    return data


def main() -> None:
    t = TICKER
    # 找一个「未来有财报」的日期做日历样本
    today = date.today()
    print(f"今天 {today}")
    for delta in (1, 3, 7):
        d = today + timedelta(days=delta)
        grab(f"calendar/earnings?date={d.isoformat()}", f"日历 T+{delta} {d.isoformat()}")
        break

    grab(f"company/{t}/earnings-surprise", f"{t} 历史发布日 + EPS")
    grab(f"quote/{t}/info?assetclass=stocks", f"{t} 公司概况")
    grab(f"quote/{t}/summary?assetclass=stocks", f"{t} 概况摘要")


if __name__ == "__main__":
    main()
