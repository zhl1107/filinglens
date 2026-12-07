"""
探「实时」到底能实时到什么程度 + 新闻源通不通。

要回答四个问题，全部用真实请求打，不靠印象：

  1. **批量报价**：新浪 `list=gb_nvda,gb_aapl,...` 一次能不能拿多只？
     （能的话，「N 只票每秒各一次」就能压成「每秒一次」，这是实时推送的前提）
  2. **源站自身的更新节奏**：连打 12 次，看价格/时刻多久变一次、
     报价时刻的秒位是怎么走的 —— 决定「1 秒一刷」有没有意义。
  3. **分时（分钟级）数据**：新浪 / 东财有没有美股当日分时接口？
     有的话画真分时图，而不是只能用「打开页面以来」的 tick。
  4. **新闻源**：财联社电报、东财快讯、东财个股新闻的公开接口能不能直连。

跑法：
    ./.venv/Scripts/python.exe tools/probe_realtime.py [代码 ...]
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from core import quotes  # noqa: E402

CODES = [c.upper() for c in sys.argv[1:]] or ["NVDA", "AAPL", "TSLA", "AMD"]
HDR = dict(quotes._UA)

# `quotes.PROXY` 是字符串（给 requests 的单个 URL），而 requests 的 `proxies=` 要的是字典。
# 探针里想「待会儿试代理、待会儿试直连」，所以在这里自己拼字典。
PROXY = {"http": quotes.PROXY, "https": quotes.PROXY} if quotes.PROXY else None


def h(title: str) -> None:
    print("\n" + "=" * 74)
    print(" " + title)
    print("=" * 74)


# ---------------------------------------------------------------- 1. 批量
h("1. 批量报价：一次请求能不能拿多只")
sina_hdr = {**HDR, "Referer": "https://finance.sina.com.cn"}
lst = ",".join(f"gb_{c.lower()}" for c in CODES)
try:
    t0 = time.time()
    r = requests.get(f"https://hq.sinajs.cn/list={lst}", headers=sina_hdr, timeout=12)
    r.encoding = "gbk"
    cost = (time.time() - t0) * 1000
    lines = [ln for ln in r.text.splitlines() if ln.strip()]
    print(f"  请求 {len(CODES)} 只 → HTTP {r.status_code}，{cost:.0f} ms，"
          f"返回 {len(lines)} 行")
    for ln in lines:
        name = ln.split('"')[0].split("=")[-1]
        body = ln.split('"')[1].split(",") if '"' in ln else []
        price = body[1] if len(body) > 1 else "?"
        print(f"    {name:22s} last={price}")
    print(f"  → 批量{'可用 ✅（这是实时推送的关键前提）' if len(lines) == len(CODES) else '不可用 ❌'}")
except Exception as exc:                     # noqa: BLE001
    print(f"  ❌ 失败：{type(exc).__name__}: {exc}")

# ---------------------------------------------------------------- 2. 更新节奏
h("2. 源站自身的更新节奏：连打 12 次，看哪些字段在变")
prev = None
for i in range(12):
    try:
        t0 = time.time()
        r = requests.get(f"https://hq.sinajs.cn/list=gb_{CODES[0].lower()}",
                         headers=sina_hdr, timeout=10)
        r.encoding = "gbk"
        body = r.text.split('"')[1].split(",")
        cost = (time.time() - t0) * 1000
        now = (body[1], body[2], body[21], body[22], body[24], body[27])
        mark = ""
        if prev is not None:
            changed = [n for n, a, b in zip(("last", "pct", "ext", "ext_pct", "ext_time", "ext_vol"), prev, now)
                       if a != b]
            mark = (" ← 变了：" + ",".join(changed)) if changed else "（同上）"
        print(f"  #{i:02d} {cost:5.0f}ms  last={now[0]:>10s} pct={now[1]:>7s} "
              f"ext={now[2]:>10s} ext_time={now[4]:<20s} vol={now[5]:>9s}{mark}")
        prev = now
    except Exception as exc:                 # noqa: BLE001
        print(f"  #{i:02d} ❌ {type(exc).__name__}: {exc}")
    time.sleep(1.0)
print("  （看 ext_time 的秒位：如果一分钟只跳一次，说明源站本身就是分钟级快照，"
      "\n   那么 1 秒一刷拿到的是「同一份快照被重复读」——这一点必须对用户讲清楚）")

# ---------------------------------------------------------------- 3. 分时
h("3. 分时（分钟级）数据：有没有美股当日分时接口")
CANDIDATES = [
    ("新浪 US_MinKService",
     "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20t=/US_MinKService.getMinK"
     f"?symbol={CODES[0].lower()}&type=5"),
    ("东财 trends2(105)",
     "https://push2his.eastmoney.com/api/qt/stock/trends2/get"
     f"?secid=105.{CODES[0]}&fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55&ndays=1&iscr=0"),
    ("东财 trends2(105,ut)",
     "https://push2his.eastmoney.com/api/qt/stock/trends2/get"
     f"?secid=105.{CODES[0]}&ut=fa5fd1943c7b386f172d6893dbfba10b"
     "&fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55&ndays=1&iscr=0"),
    ("腾讯 minute",
     f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param=us{CODES[0]},m1,,,320,qfq"),
]
for label, url in CANDIDATES:
    try:
        r = requests.get(url, headers={**HDR, "Referer": "https://quote.eastmoney.com/"},
                         timeout=10, proxies=PROXY)
        txt = r.text or ""
        ok = r.status_code == 200 and len(txt) > 60 and ("null" not in txt[:200].lower())
        print(f"  [{ '✅' if ok else '❌' }] {label:22s} HTTP {r.status_code} "
              f"{len(txt):>6d} 字符  {txt[:110]!r}")
    except Exception as exc:                 # noqa: BLE001
        print(f"  [❌] {label:22s} {type(exc).__name__}: {exc}")

# ---------------------------------------------------------------- 4. 新闻
h("4. 新闻 / 快讯源能不能直连")
NEWS = [
    ("财联社电报", "https://www.cls.cn/nodeapi/telegraphList?app=CailianpressWeb"
                   "&os=web&sv=7.7.5&category=&lastTime=&rn=20",
     {"Referer": "https://www.cls.cn/telegraph"}),
    ("东财快讯", "https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
                 "?client=web&biz=web_news_col&column=345&order=1&needInteractData=0"
                 "&page_index=1&page_size=10&req_trace=1", {}),
    ("东财个股新闻(搜索)",
     "https://search-api-web.eastmoney.com/search/jsonp?cb=cb"
     "&param=%7B%22uid%22%3A%22%22%2C%22keyword%22%3A%22NVDA%22%2C%22type%22%3A%5B%22cmsArticleWebOld%22%5D"
     "%2C%22client%22%3A%22web%22%2C%22clientType%22%3A%22web%22%2C%22clientVersion%22%3A%22curr%22"
     "%2C%22param%22%3A%7B%22cmsArticleWebOld%22%3A%7B%22searchScope%22%3A%22default%22%2C%22sort%22%3A%22default%22"
     "%2C%22pageIndex%22%3A1%2C%22pageSize%22%3A10%7D%7D%7D", {}),
    ("Nasdaq 个股新闻",
     f"https://api.nasdaq.com/api/news/topic/articlebysymbol?q={CODES[0]}|STOCKS&offset=0&limit=10&fallback=true",
     {"Referer": f"https://www.nasdaq.com/market-activity/stocks/{CODES[0].lower()}"}),
]
for label, url, extra in NEWS:
    try:
        r = requests.get(url, headers={**HDR, **extra}, timeout=12,
                         proxies=PROXY)
        txt = (r.text or "").replace("\n", " ")
        print(f"  [{ '✅' if r.status_code == 200 and len(txt) > 80 else '❌' }] "
              f"{label:18s} HTTP {r.status_code} {len(txt):>6d} 字符  {txt[:120]!r}")
    except Exception as exc:                 # noqa: BLE001
        print(f"  [❌] {label:18s} {type(exc).__name__}: {exc}")

h("5. SEC 近期表单（8-K / 6-K 就是「公司大事件」的权威来源）")
try:
    from core import edgar_client
    rows = edgar_client.list_filings(CODES[0], form="8-K", limit=6)
    print(f"  {CODES[0]} 最近 8-K：{len(rows)} 条")
    for x in rows:
        print(f"    {x.filing_date}  {getattr(x, 'form', '8-K'):8s} "
              f"acc={getattr(x, 'accession_no', '?')}")
except Exception as exc:                     # noqa: BLE001
    print(f"  ❌ {type(exc).__name__}: {exc}")

print()
