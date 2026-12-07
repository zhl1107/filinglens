# -*- coding: utf-8 -*-
"""
回测选股下拉框的搜索层 —— **全离线**（关键路径不发请求）。

为什么值得单独测
----------------
这个下拉框出过两个都很隐蔽的问题：

  · **搜不到「闪迪」。** 内置清单只有纳指100 + ETF + A 股，SNDK 是 2025 年
    2 月才从西部数据分拆上市的，清单里没有它 → 本地 0 命中 → 走联网检索。
    而联网那条路冷启动实测要 10 秒，用户看到的是「没有匹配的标的」，
    于是得出「连闪迪都没有」的结论。**「搜不到」和「太慢」在这里是同一个 bug。**

  · **搜「闪迪」第一个结果是「纳斯达克」。** 源站在「没找到」时会回一串
    「猜你想搜」（纳斯达克 / SK海力士 / 英伟达 / 美光 / 特斯拉），
    而 SNDK 排在第五。用户点第一个，回测出来的是另一家公司 —— 安静地错。

所以这里钉四件事：
  【一】清单里真的有 SNDK（且中文名就是「闪迪」），并且没有重复代码
  【二】本地过滤就能命中，不依赖联网
  【三】中文查询会**丢掉名称里不含该词**的联网结果
  【四】搜索建议的超时不能退回到「8 秒 + 重试」那种会卡住下拉框的设置

跑法（不联网、不需要服务）：
    ./.venv/Scripts/python.exe tools/test_symbol_search.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import quotes, symbols_catalog as S  # noqa: E402

PASS = 0
FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}" + (f"  ← {extra}" if extra else ""))


def section(t: str) -> None:
    print(f"\n【{t}】")


rows = S.catalog()
codes = [r["code"] for r in rows]

section("一、清单：常见中文名必须能秒开")
sndk = [r for r in rows if r["code"] == "SNDK"]
check(len(sndk) == 1, "SNDK 在清单里且只出现一次", str(sndk))
check(bool(sndk) and sndk[0]["name"] == "闪迪", "SNDK 的中文名是「闪迪」", str(sndk))
check(bool(sndk) and sndk[0]["group"] == "美股常见", "SNDK 归在「美股常见」组")
check(len(rows) == len(set(codes)), "清单没有重复代码",
      str([c for c in set(codes) if codes.count(c) > 1][:5]))
check(len(rows) >= 270, f"清单规模没有被削掉（当前 {len(rows)} 条）")
# 抽几个上一版缺失的常见名字，防止以后又被人删掉
for code, name in [("WDC", "西部数据"), ("KO", "可口可乐"), ("BA", "波音"), ("TSM", "台积电")]:
    hit = [r for r in rows if r["code"] == code]
    check(bool(hit) and hit[0]["name"] == name, f"{code} = {name} 在清单里")

section("二、本地过滤就能命中（不依赖联网）")
for kw, want in [("闪迪", "SNDK"), ("sndk", "SNDK"), ("西部", "WDC"), ("可口可乐", "KO")]:
    got = S.search(kw, limit=5)
    check(bool(got) and got[0]["code"] == want, f"搜「{kw}」第一条是 {want}",
          str([g["code"] for g in got]))


section("三、中文查询要丢掉「猜你想搜」的噪声")
# 用真实抓到的噪声当夹具：源站搜「闪迪」时回的就是这一串
_NOISE = [
    {"ticker": ".IXIC", "name": "纳斯达克"},
    {"ticker": "SKHY", "name": "SK海力士"},
    {"ticker": "NVDA", "name": "英伟达"},
    {"ticker": ".NDX", "name": "纳斯达克100"},
    {"ticker": "SNDK", "name": "闪迪"},
    {"ticker": "MU", "name": "美光"},
]

import app as A  # noqa: E402  只有这一段需要 Flask 应用

_real_search = quotes.search_stocks
quotes.search_stocks = lambda kw, limit=10: list(_NOISE)   # 断网：不外呼
try:
    client = A.app.test_client()
    d = client.get("/api/backtest/resolve?q=" + "闪迪").get_json()
    res = d.get("results") or []
    names = [r["name"] for r in res]
    check(bool(res) and res[0]["code"] == "SNDK", "搜「闪迪」第一条是 SNDK", str(names))
    check("纳斯达克" not in names, "「纳斯达克」这类猜你想搜被过滤掉", str(names))
    check("SK海力士" not in names, "「SK海力士」被过滤掉", str(names))
    check(all("闪迪" in n for n in names if n), "保留下来的都真的含「闪迪」", str(names))

    # 英文/代码查询不套这个规则：搜 sndk 时名称里没有 sndk 也是对的
    d2 = client.get("/api/backtest/resolve?q=sndk").get_json()
    codes2 = [r["code"] for r in (d2.get("results") or [])]
    check("SNDK" in codes2, "搜代码 sndk 仍然命中", str(codes2))

    # 纯中文查询连「模糊但要命」的噪声都要挡：只留真的相关
    d3 = client.get("/api/backtest/resolve?q=" + "不存在的东西").get_json()
    check((d3.get("results") or []) == [], "完全搜不到时返回空列表而不是噪声",
          str([r["name"] for r in (d3.get("results") or [])]))
finally:
    quotes.search_stocks = _real_search

section("四、搜索建议的超时必须够短")
check(quotes._SUGGEST_TIMEOUT <= 4,
      f"下拉框用的超时 ≤ 4 秒（当前 {quotes._SUGGEST_TIMEOUT}s）")
check(quotes._SUGGEST_TIMEOUT > 1, "也不能短到正常网络都失败")
# 三个源都要用这个常量，别改回去写死 8 秒
import inspect  # noqa: E402

for fn in (quotes._em_suggest, quotes._sina_suggest, quotes._tencent_suggest):
    src = inspect.getsource(fn)
    check("_SUGGEST_TIMEOUT" in src and "retries=0" in src,
          f"{fn.__name__} 用 _SUGGEST_TIMEOUT 且不重试")


print()
print(f"  结论：{PASS} 通过 / {FAIL} 失败")
sys.exit(1 if FAIL else 0)
