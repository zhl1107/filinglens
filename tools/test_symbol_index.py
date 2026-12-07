# -*- coding: utf-8 -*-
"""
全市场代码索引：模糊匹配的排序规则（离线，不联网）。

用户要求（2026-10-21）：「输入的时候就有联想词，可以模糊搜公司。
我输入一个 s，就可以有 SNDK 和其他带 s 的公司」。

用原来的联网检索做不到：实测 `/api/search?q=s` 返回
`S, SKHY, SPCX, AAGAF, AGMRF, .IXIC` —— **SNDK 根本不在**。
所以加了本地索引（Nasdaq screener，6956 只）。

这里锁住两件最容易写错的事：
  1. **大小写**：`q` 是小写的，`symbol` 是大写的。不统一就一条都匹配不到
     （`"SNDK".startswith("sndk")` 是 False）。
  2. **单字母不能走名字匹配**：每只股票的名字里都有 "Stock"，
     允许名字匹配的话，输入 `s` 会命中 GOOG / TSM，真正的 SNDK 被挤掉。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import symbol_index as si     # noqa: E402

PASS = FAIL = 0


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


def row(sym: str, cap: float, name: str = "") -> dict:
    return {"ticker": sym, "name": name or sym, "market_cap": cap,
            "sector": "", "short_name": name or sym}


# 一份小号假索引：特意包含「名字里有 Stock」但代码不以 s 开头的票
FAKE = [
    row("SNDK", 198e9, "Sandisk"),
    row("SBUX", 113e9, "Starbucks"),
    row("SAP", 281e9, "SAP SE"),
    row("S", 7.6e9, "SentinelOne Inc. Class A Common Stock"),
    row("GOOG", 2093e9, "Alphabet Inc. Class C Capital Stock"),
    row("TSM", 1300e9, "Taiwan Semiconductor Manufacturing"),
    row("MU", 1014e9, "Micron Technology"),
    row("SNOW", 113e9, "Snowflake"),
]
_REAL_LOAD = si._load
si._load = lambda: FAKE
si.ensure_async = lambda: None       # 别让它真去联网建索引

try:
    section("1. 大小写必须统一（否则 SNDK 匹配不到）")
    hit = si.search("SNDK", limit=5)
    check([r["ticker"] for r in hit][:1] == ["SNDK"], "大写 SNDK 命中", str(hit[:1]))
    hit2 = si.search("sndk", limit=5)
    check([r["ticker"] for r in hit2][:1] == ["SNDK"], "小写 sndk 也能命中", str(hit2[:1]))

    section("2. 单字母只走代码前缀（用户要的「s → 一堆 S 开头的公司」）")
    s_hits = [r["ticker"] for r in si.search("s", limit=10)]
    check("SNDK" in s_hits, "s 能搜到 SNDK", str(s_hits))
    check("SBUX" in s_hits, "s 能搜到 SBUX", str(s_hits))
    check("GOOG" not in s_hits,
          "s 不会因为名字里有 Stock 就带出 GOOG", str(s_hits))
    check("TSM" not in s_hits, "s 不会带出 TSM", str(s_hits))
    check(all(t.upper().startswith("S") for t in s_hits),
          "单字母结果全部以 S 开头", str(s_hits))

    section("3. 先按匹配优先级，再按市值（大票优先）")
    all_s = si.search("s", limit=10)
    caps = [r["market_cap"] for r in all_s]
    # 第一条是「S」这只票 —— 它跟查询**完全相等**，优先级高于前缀匹配，
    # 所以哪怕市值只有 7.6B 也排第一。这是有意的：输入完整代码时，
    # 用户要的就是那只票，不该被一堆市值更大的前缀命中挤到后面。
    check(all_s[0]["ticker"] == "S", "精确代码匹配排第一", all_s[0]["ticker"])
    rest = caps[1:]
    check(rest == sorted(rest, reverse=True),
          "其余（前缀匹配）按市值递减", str([round(c / 1e9, 1) for c in caps]))
    # SAP 281B > SNDK 198B > SBUX 113B
    order = [r["ticker"] for r in all_s]
    check(order.index("SAP") < order.index("SNDK") < order.index("SBUX"),
          "SAP > SNDK > SBUX 的顺序对", str(order))

    section("4. 多字符可以走名字前缀（sbux → Starbucks）")
    check([r["ticker"] for r in si.search("star", limit=3)][:1] == ["SBUX"],
          "star 命中 Starbucks", str([r["ticker"] for r in si.search("star", limit=3)]))

    section("5. 完全没有匹配时返回空，不报错")
    check(si.search("zzzzq", limit=5) == [], "查不到返回空列表")

    section("6. 索引为空时也必须安全返回（调用方好回落联网）")
    si._load = lambda: []
    check(si.search("s", limit=5) == [], "空索引返回空列表，不抛异常")

    section("7. _short_name 去掉没用的尾巴")
    check(si._short_name("Sandisk Corporation Common Stock") == "Sandisk Corporation",
          "去掉 Common Stock", si._short_name("Sandisk Corporation Common Stock"))
    check(si._short_name("Alphabet Inc. Class C Capital Stock")
          == "Alphabet Inc. Class C",
          "去掉 Capital Stock（连 Capital 一起，它也是噪声）",
          si._short_name("Alphabet Inc. Class C Capital Stock"))
    check(si._short_name("") == "", "空名字不炸")

finally:
    si._load = _REAL_LOAD

print("\n" + "=" * 60)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 60)
sys.exit(1 if FAIL else 0)
