"""
把「实时/分时/新闻」四个候选接口的真实结构打出来。

为什么单写一个：这几个接口的字段名靠猜必错（东财给的是 **CSV 字符串数组**，
不是对象数组；Nasdaq 的新闻正文居然放在 `title` 字段里）。先把结构看清楚，
再写解析，省得靠 KeyError 反推。

跑法：
    ./.venv/Scripts/python.exe tools/probe_realtime_schema.py [代码]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from core import quotes  # noqa: E402

CODE = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()
HDR = dict(quotes._UA)
# 东财 / 新浪都是**国内站，必须直连**（走代理反而会被拒：RemoteDisconnected）；
# 只有 Nasdaq 那类海外站才需要代理。这里分开两支，别混用一个。
PROXY = None
PROXY_OVERSEAS = {"http": quotes.PROXY, "https": quotes.PROXY} if quotes.PROXY else None


def h(t: str) -> None:
    print("\n" + "=" * 76)
    print(" " + t)
    print("=" * 76)


# ------------------------------------------------ 1. 东财当日分时 trends2
h(f"1. 东财 trends2 —— {CODE} 当日分时")
url = ("https://push2his.eastmoney.com/api/qt/stock/trends2/get"
       f"?secid=105.{CODE}&fields1=f1,f2,f3,f4,f5,f6,f7,f8"
       "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=1&iscr=0")
r = requests.get(url, headers={**HDR, "Referer": "https://quote.eastmoney.com/"},
                 timeout=12, proxies=PROXY)
j = r.json()
d = (j or {}).get("data") or {}
print(f"  rc={j.get('rc')}  顶层键={sorted(j.keys())}")
print(f"  data 键 = {sorted(d.keys())}")
print(f"  code={d.get('code')} market={d.get('market')} name={d.get('name')}")
print(f"  preClose={d.get('preClose')} prePrice={d.get('prePrice')}")
tr = d.get("trends") or []
print(f"  trends: {len(tr)} 行，每行是逗号分隔字符串")
for row in tr[:2] + (["..."] if len(tr) > 4 else []) + tr[-3:]:
    print(f"    {row!r}")
if tr and isinstance(tr[0], str):
    print(f"  → 单行字段数 = {len(tr[0].split(','))}，"
          f"fields2 顺序为 f51..f58 = 时间,开,收,最高,最低,成交量,成交额,均价")
print(f"  第一行时间 = {tr[0].split(',')[0] if tr and isinstance(tr[0], str) else '?'}")
print(f"  最后一行时间 = {tr[-1].split(',')[0] if tr and isinstance(tr[-1], str) else '?'}")

# ------------------------------------------------ 2. 东财个股新闻
h(f"2. 东财个股新闻搜索 —— {CODE}")
import urllib.parse  # noqa: E402

param = {
    "uid": "", "keyword": CODE, "type": ["cmsArticleWebOld"], "client": "web",
    "clientType": "web", "clientVersion": "curr",
    "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "time",
                                  "pageIndex": 1, "pageSize": 8,
                                  "preTag": "", "postTag": ""}},
}
u = ("https://search-api-web.eastmoney.com/search/jsonp?cb=cb&param="
     + urllib.parse.quote(json.dumps(param, ensure_ascii=False, separators=(",", ":"))))
r = requests.get(u, headers={**HDR, "Referer": "https://so.eastmoney.com/"},
                 timeout=12, proxies=PROXY)
txt = r.text
body = txt[txt.find("(") + 1: txt.rfind(")")]
j = json.loads(body)
res = (j.get("result") or {}).get("cmsArticleWebOld") or []
print(f"  hitsTotal={j.get('hitsTotal')} 返回 {len(res)} 条")
if res:
    print(f"  单条字段 = {sorted(res[0].keys())}")
    for it in res[:4]:
        print(f"    [{it.get('date')}] {str(it.get('title'))[:70]}")
        print(f"         url={str(it.get('url'))[:100]}  media={it.get('mediaName')}")

# ------------------------------------------------ 3. Nasdaq 个股新闻
h(f"3. Nasdaq 个股新闻 —— {CODE}")
u = (f"https://api.nasdaq.com/api/news/topic/articlebysymbol?q={CODE}|STOCKS"
     "&offset=0&limit=8&fallback=true")
r = requests.get(u, headers={**HDR,
                            "Referer": f"https://www.nasdaq.com/market-activity/stocks/{CODE.lower()}"},
                 timeout=20, proxies=PROXY_OVERSEAS)
j = r.json()
rows = ((j or {}).get("data") or {}).get("rows") or []
print(f"  返回 {len(rows)} 条")
if rows:
    print(f"  单条字段 = {sorted(rows[0].keys())}")
    for it in rows[:4]:
        print(f"    [{it.get('created')} / {it.get('ago')}] {str(it.get('title'))[:80]}")
        print(f"         url={str(it.get('url'))[:110]}")

# ------------------------------------------------ 4. SEC 8-K 结构
h("4. SEC 近期表单的结构（8-K/6-K 是权威的「公司大事件」）")
from core import edgar_client  # noqa: E402

for form in ("8-K", "6-K"):
    try:
        rows = edgar_client.list_filings(CODE, form=form, limit=3)
    except Exception as exc:                     # noqa: BLE001
        print(f"  {form}: {type(exc).__name__}: {exc}")
        continue
    print(f"  {form}: {len(rows)} 条")
    for x in rows[:3]:
        print(f"    type={type(x).__name__} "
              f"vars={ {k: v for k, v in vars(x).items()} if hasattr(x, '__dict__') else x }")

print()
