# -*- coding: utf-8 -*-
"""
收尾摘要（页面底部红色大字块）的离线单测。

为什么单独测：这块是「把四个维度压成一句话」，最容易出两类错 ——
  1. **算错**：把 yoy 当绝对值、把家数算错，页面就会出现一个很好看的错数字；
  2. **越界**：把「分析师一致买入」写成「建议买入」—— 那是本工具的结论，
     直接违反 docs/kb/14 定的边界。
所以下面既验数字，也验措辞里**没有**祈使式买卖词。

`_advice_summary` 是纯函数（只吃 calls 列表），不联网、秒级。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import agent          # noqa: E402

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


def mk(fin=None, av=None, fch=None) -> list[dict]:
    """拼一份 tools 调用结果，形状与 stock_tools.call_tool 返回一致。"""
    calls = []
    if fin is not None:
        calls.append({"tool": "get_financials", "ok": True, "data": fin})
    if av is not None:
        calls.append({"tool": "get_analyst_view", "ok": True, "data": av})
    if fch is not None:
        calls.append({"tool": "get_filing_changes", "ok": True, "data": fch})
    return calls


def fin(yoy=None, nm=None) -> dict:
    row = {}
    if yoy is not None:
        row["yoy_revenue"] = yoy
    if nm is not None:
        row["net_margin"] = nm
    return {"annual": [row]}


def av(buy=None, hold=None, sell=None, low=None, high=None) -> dict:
    tp = {}
    for k, v in (("buy", buy), ("hold", hold), ("sell", sell), ("low", low), ("high", high)):
        if v is not None:
            tp[k] = v
    return {"target_price": tp}


# ---------------------------------------------------------------- 基本

section("营收同比的标签：这是形容规模，不是评级")
cases = [
    (65.47, "营收高增长"), (30.0, "营收高增长"), (29.9, "营收稳增"),
    (5.0, "营收稳增"), (4.9, "营收持平"), (0.0, "营收持平"), (-0.1, "营收下滑"),
]
for yoy, want in cases:
    s = agent._advice_summary(mk(fin=fin(yoy=yoy)), "TEST")
    tags = (s or {}).get("tags") or []
    check(want in tags, f"营收同比 {yoy:+.1f}% → 「{want}」", str(tags))

section("数字格式")
s = agent._advice_summary(mk(fin=fin(yoy=65.47, nm=55.6)), "NVDA")
m = {x["k"]: x["v"] for x in (s or {}).get("metrics", [])}
check(m.get("营收同比") == "+65.5%", "营收同比保留一位小数并带正号", str(m))
check(m.get("净利率") == "55.6%", "净利率保留一位小数", str(m))


# ---------------------------------------------------------------- 第三方

section("分析师分布：引用第三方，且带家数")
def av_tags(b, h, se):
    s = agent._advice_summary(mk(av=av(buy=b, hold=h, sell=se)), "T")
    return (s or {}).get("tags") or []


check(any("一致买入" in t for t in av_tags(33, 0, 0)), "33/33 买入 → 一致买入", str(av_tags(33, 0, 0)))
check(any("多数买入" in t for t in av_tags(20, 10, 3)), "20/33 买入 → 多数买入", str(av_tags(20, 10, 3)))
check(any("多数卖出" in t for t in av_tags(5, 5, 20)), "20/30 卖出 → 多数卖出", str(av_tags(5, 5, 20)))
check(any("分歧" in t for t in av_tags(10, 10, 10)), "10/10/10 → 分歧较大", str(av_tags(10, 10, 10)))
check(any("33家" in t for t in av_tags(33, 0, 0)), "标签里带家数", str(av_tags(33, 0, 0)))

section("目标价区间")
s = agent._advice_summary(mk(av=av(buy=33, hold=0, sell=0, low=275.0, high=465.0)), "NVDA")
m = {x["k"]: x["v"] for x in (s or {}).get("metrics", [])}
check(m.get("第三方目标价") == "$275 ~ $465", "目标价区间格式", str(m))


# ---------------------------------------------------------------- 披露

section("披露变化：只计数，不判断方向")
def fch_tags(added, removed):
    s = agent._advice_summary(mk(fch={"stats": {"added": added, "removed": removed}}), "T")
    return (s or {}).get("tags") or []


check(any("新增 6 条" in t for t in fch_tags(16, 10)), "增 16 减 10 → 新增 6 条", str(fch_tags(16, 10)))
check(any("减少" in t for t in fch_tags(10, 16)), "减多于增 → 披露减少", str(fch_tags(10, 16)))
check(any("有增有减" in t for t in fch_tags(5, 5)), "增减相等 → 有增有减", str(fch_tags(5, 5)))
# 分析还在跑（没有 stats）时不能瞎编一条
s = agent._advice_summary(mk(fch={"status": "running"}), "T")
check(s is None, "分析未完成时不生成披露标签", str(s))


# ---------------------------------------------------------------- 边界

section("边界：绝不给本工具的买卖结论")
s = agent._advice_summary(
    mk(fin=fin(yoy=65.47, nm=55.6),
       av=av(buy=33, hold=0, sell=0, low=275.0, high=465.0)), "NVDA")
blob = " ".join((s or {}).get("tags", [])) + " " + " ".join(
    m["k"] + m["v"] for m in (s or {}).get("metrics", [])) + " " + ((s or {}).get("footer") or "")
forbidden = [p for p in agent._FORBIDDEN_OUTPUT_PAT if p in blob]
check(not forbidden, "摘要里没有祈使式买卖指令", f"出现 {forbidden}")
check("一致买入" in blob, "但允许引用第三方的一致评级（带家数）")
check("不构成投资建议" in blob, "脚注明确写了不构成投资建议")

section("空输入")
check(agent._advice_summary([], "NVDA") is None, "没有任何工具结果 → None")
check(agent._advice_summary(mk(fin=fin()), None) is None, "没有 ticker → None（不生成摘要）")
check(agent._advice_summary(mk(fin={"annual": [{}]}), "T") is None, "字段全空 → None")
check(agent._advice_summary([{"tool": "get_quote", "ok": False, "data": {}}], "T") is None,
      "失败的工具结果不参与摘要")

print("\n" + "=" * 60)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 60)
sys.exit(1 if FAIL else 0)
