# -*- coding: utf-8 -*-
"""
财报日历：日期裁剪 + 逐日均衡展示（离线，不联网）。

用户反馈（2026-10-21）两条，都在这条链路上：
  1. 「这不应该显示过去的财报啊，应该从提问的日子往后」
     —— 「本月」被解析成 10-01~10-31，结果前 20 天（都已发生）占满了版面，
        真正的重点（10/27 Visa、10/28 微软谷歌、10/29 亚马逊）反而看不到。
  2. 「日报材料也不完全」
     —— 原来的展示是 `items[:limit]`：一天动辄 90~219 家，
        200 条的额度只够装下前两天，**10/23 之后一条都进不来**。

`_calendar_day_result` 被替换成假源，直接观察选择逻辑；真实网络只会让测试变慢变脆。
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import stock_tools as st      # noqa: E402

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


def row(sym: str, cap: float, *, when: str = "time-after-hours") -> dict:
    return {
        "symbol": sym, "name": sym.title(), "time": when,
        "epsForecast": "$1.00", "marketCap": f"${cap:,.0f}",
    }


REAL = st._calendar_day_result
FAKE: dict[str, list[dict]] = {}
FAIL_DAYS: set[str] = set()


def fake_day(d: date):
    key = d.isoformat()
    if key in FAIL_DAYS:
        return [], False
    return FAKE.get(key, []), True


st._calendar_day_result = fake_day

try:
    today = date.today()

    # 造一周的数据：每天 3 家，市值递减；其中一天故意「很多家」
    days = [today + timedelta(days=i) for i in range(0, 7)]
    for i, d in enumerate(days):
        FAKE[d.isoformat()] = [
            row(f"BIG{i}", 900e9),
            row(f"MID{i}", 300e9),
            row(f"SML{i}", 10e9),
        ]
    # 让最后一天有 300 家（模拟真实的一天几百家，且总量超过 200 的展示上限）
    FAKE[days[-1].isoformat()] = [row(f"X{j:03d}", 800e9 - j * 1e9) for j in range(300)]

    # ---------------------------------------------------------------- 1
    section("1. 区间跨过今天 → 掐掉过去（用户要求「从提问的日子往后」）")
    past_start = (today - timedelta(days=5)).isoformat()
    r = st.get_earnings_calendar(past_start, days[-1].isoformat(), limit=50)
    d = r["data"]
    check(d["start"] == today.isoformat(), "起点被裁到今天", d["start"])
    check(d["trimmed_past"] is True, "如实标记「已经裁过」", str(d["trimmed_past"]))
    check(all(it["date"] >= today.isoformat() for it in d["items"]),
          "没有任何一条落在今天之前",
          str([it["date"] for it in d["items"] if it["date"] < today.isoformat()][:3]))
    check(past_start in (r.get("text") or ""), "说明里保留了「你原本问的是哪天」",
          (r.get("text") or "")[:80])

    section("2. 整段都在过去 → 照答（不能把「上个月」也裁空）")
    old_start = (today - timedelta(days=40)).isoformat()
    old_end = (today - timedelta(days=35)).isoformat()
    r2 = st.get_earnings_calendar(old_start, old_end, limit=10)
    check(r2["data"]["trimmed_past"] is False, "不裁过去", str(r2["data"]["trimmed_past"]))
    check(r2["data"]["start"] == old_start, "起点就是用户给的", r2["data"]["start"])

    # ---------------------------------------------------------------- 3
    section("3. 逐日均衡：每一天都必须出现（不能只装满前几天）")
    r3 = st.get_earnings_calendar(today.isoformat(), days[-1].isoformat(), limit=14)
    d3 = r3["data"]
    covered = {it["date"] for it in d3["items"]}
    check(len(covered) == len(days),
          f"7 天全部有代表（实际 {len(covered)} 天）", str(sorted(covered)))
    check(d3["shown"] == 14, "名额用完", str(d3["shown"]))
    # 每天至少 1 条；因为轮流发，14 条 / 7 天 = 每天 2 条
    per = {}
    for it in d3["items"]:
        per[it["date"]] = per.get(it["date"], 0) + 1
    check(all(v >= 2 for v in per.values()), "各天雨露均沾（每天 ≥2 条）", str(per))

    section("4. 每天内部按市值从大到小（大公司优先）")
    order = [it["ticker"] for it in d3["items"] if it["date"] == days[0].isoformat()]
    check(order == ["BIG0", "MID0"], "市值大的排前面", str(order))

    section("5. 一天几百家时，也要能拿到头部公司")
    r5 = st.get_earnings_calendar(today.isoformat(), days[-1].isoformat(), limit=200)
    last_day = [it["ticker"] for it in r5["data"]["items"]
                if it["date"] == days[-1].isoformat()]
    check(last_day[:3] == ["X000", "X001", "X002"], "大市值在前", str(last_day[:3]))
    check(len(last_day) >= 20, f"大户那天也能展示多条（{len(last_day)} 条）", str(len(last_day)))

    section("6. 截断必须如实上报，不能假装给全了")
    check(r5["data"]["truncated"] is True, "标记 truncated", str(r5["data"]["truncated"]))
    check(r5["data"]["total"] > r5["data"]["shown"], "total > shown", 
          f"{r5['data']['total']} vs {r5['data']['shown']}")
    check("截断" in (r5.get("note") or "") or "只展示" in (r5.get("note") or ""),
          "note 里说明只展示了一部分", (r5.get("note") or "")[:80])

    section("7. 单日取数失败要重试一次，且失败要如实标注")
    bad_day = days[2].isoformat()
    FAIL_DAYS.add(bad_day)
    r7 = st.get_earnings_calendar(today.isoformat(), days[-1].isoformat(), limit=50)
    # 第一次失败 → 重试仍是失败（我们的假源一直失败）→ 必须出现在 failed_dates
    check(bad_day in (r7["data"]["failed_dates"] or []),
          "失败那天被记进 failed_dates", str(r7["data"]["failed_dates"]))
    check("取数失败" in (r7.get("note") or ""), "note 提醒结果不完整",
          (r7.get("note") or "")[:100])
    FAIL_DAYS.clear()

    section("8. 按公司过滤仍然有效")
    r8 = st.get_earnings_calendar(today.isoformat(), days[-1].isoformat(),
                                  limit=50, tickers=["MID1"])
    got = {it["ticker"] for it in r8["data"]["items"]}
    check(got == {"MID1"}, "只返回被指定的公司", str(got))

finally:
    st._calendar_day_result = REAL

print("\n" + "=" * 60)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 60)
sys.exit(1 if FAIL else 0)
