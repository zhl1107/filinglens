# -*- coding: utf-8 -*-
"""
财务基本面（SEC XBRL）与第三方分析师看法的单元测试 —— **全离线**，不联网。

这两个模块是「这只股票怎么样」的材料来源，最要紧的性质是**数据口味的正确性**：
  · 单季 vs「年初至今累计」必须分开 —— 181 天的行如果不丢，就会拿半年累计
    去和去年单季做同比，数字算得出来、看着也像真的，但完全是错的；
  · 同一期的多次申报要按 `filed` 取最新（重述）；
  · 不同 tag 覆盖同一期时按优先级取（现代准则 tag 优先）；
  · 比率算不出来时返回 None，**不用 0 冒充**；
  · 「两个端点的家数对不上」这类不一致要**如实报出来**，不许抹平。

最后两条尤其重要：「没这个数」和「这个数是 0」在财务里是两回事，
把它们混起来的报表是不能用的。

末尾有一组打真源的冒烟断言（可跳过），验证源站今天还认这个用法。

跑法（离线部分不需要联网）：
    ./.venv/Scripts/python.exe tools/test_financials.py
    ./.venv/Scripts/python.exe tools/test_financials.py --live   # 加上真源冒烟
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import analyst, xbrl  # noqa: E402

PASS = 0
FAIL = 0
LIVE = "--live" in sys.argv


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"✅ {label}" + (f"：{extra}" if extra else ""))
    else:
        FAIL += 1
        print(f"❌ {label}" + (f"：{extra}" if extra else ""))
    return ok


def fact(start, end, val, form="10-Q", filed="2025-05-01", fy=2025, fp="Q1"):
    return {"start": start, "end": end, "val": val, "form": form,
            "filed": filed, "fy": fy, "fp": fp}


def usd(*rows) -> dict:
    return {"units": {"USD": list(rows)}}


def main() -> int:
    print("=" * 60)
    print(" 财务基本面 / 第三方分析师 单元测试（离线）")
    print("=" * 60)

    # ---------- 1. 期间分类 ----------
    print("\n【1】_period_kind：单季 / 半年 / 前三季 / 全年 / 认不出")
    cases = [
        ("2025-01-01", "2025-03-31", "quarter"),
        ("2025-01-01", "2025-06-30", "half"),
        ("2025-01-01", "2025-09-30", "nine"),
        ("2025-01-01", "2025-12-31", "year"),
        ("2025-01-01", "2025-02-15", None),      # 45 天：不像任何一种
        ("2025-01-01", "2027-06-30", None),      # 两年半
        ("", "2025-01-01", None),                # 缺 start
        ("bad", "worse", None),                  # 解析不了
    ]
    for s, e, want in cases:
        got = xbrl._period_kind(s, e)
        check(got == want, f"{s or '空'} → {e or '空'} = {want}", str(got))

    # ---------- 2. 跨 tag 合并 + 优先级 + 重述 ----------
    print("\n【2】_collect：跨 tag 合并、tag 优先级、同期间取最新申报")
    gaap = {
        # 现代 tag：只覆盖一个期间，值 999
        "RevenueFromContractWithCustomerExcludingAssessedTax":
            usd(fact("2025-01-01", "2025-03-31", 999)),
        # 老 tag：覆盖全部期间
        "Revenues": usd(
            fact("2025-01-01", "2025-03-31", 100, filed="2025-05-01"),
            fact("2025-01-01", "2025-03-31", 111, filed="2026-02-01"),  # 重述
            fact("2025-04-01", "2025-06-30", 120, filed="2025-08-01"),
            fact("2025-01-01", "2025-06-30", 220, filed="2025-08-01"),  # 半年累计
        ),
    }
    got = xbrl._collect(gaap, xbrl._CONCEPTS["revenue"])
    check(len(got) == 3, "合并后的期间数（累计行也是独立期间）", f"{len(got)} 个")
    q1 = got[("2025-01-01", "2025-03-31")]
    check(q1["val"] == 999, "现代 tag 优先级更高（999 压过老 tag）", str(q1["val"]))
    check(q1["tag"].startswith("RevenueFromContract"),
          "并记下了这个值来自哪个 tag", q1["tag"])

    # 拿掉现代 tag，就该看老 tag 的「同期间取最新申报」
    got2 = xbrl._collect(gaap, ["Revenues"])
    q1b = got2[("2025-01-01", "2025-03-31")]
    check(q1b["val"] == 111, "同期间多份申报 → 取 filed 最新的（重述生效）",
          str(q1b["val"]))

    # ---------- 3. 累计行不进单季 ----------
    print("\n【3】_index_by_kind：半年累计不会被当成单季")
    q_only = xbrl._index_by_kind(got, "quarter")
    vals = sorted(p["val"] for p in q_only)
    check(vals == [120, 999], "只留下 2 个真正的单季（181 天那条被排除）", str(vals))
    check(all(xbrl._period_kind(p["start"], p["end"]) == "quarter" for p in q_only),
          "留下来的每一条都真的是单季")

    # ---------- 4. 同比 ----------
    print("\n【4】_yoy：按日期找一年前那一期，找不到就返回 None")
    rows = [
        {"start": "2025-01-01", "end": "2025-03-31", "val": 110.0},
        {"start": "2024-01-01", "end": "2024-03-31", "val": 100.0},
    ]
    check(xbrl._yoy(rows, 0) == 10.0, "找到去年同期 → +10.00", str(xbrl._yoy(rows, 0)))
    check(xbrl._yoy(rows, 1) is None, "最早一期没有更早的 → None（不是 0）")

    # 缺期：向后扫不到一年前的那一期就应该返回 None，而不是拿下一期硬算
    gap = [
        {"start": "2025-01-01", "end": "2025-03-31", "val": 110.0},
        {"start": "2023-10-01", "end": "2023-12-31", "val": 90.0},   # 隔了一年半
    ]
    check(xbrl._yoy(gap, 0) is None, "中间缺期 → None，不拿别的期间顶替")

    # ---------- 5. 比率 ----------
    print("\n【5】_pct / fmt_money：算不出来返回「—」，不用 0 冒充")
    check(xbrl._pct(50, 200) == 25.0, "50/200 = 25%", str(xbrl._pct(50, 200)))
    check(xbrl._pct(None, 200) is None, "分子缺失 → None")
    check(xbrl._pct(50, 0) is None, "分母为 0 → None（不做除零兜底）")
    check(xbrl.fmt_pct(None) == "—", "格式化 None → 「—」，不是 0.00%")
    check(xbrl.fmt_money(None) == "—", "金额 None → 「—」")
    check(xbrl.fmt_money(215938000000) == "2159.38 亿", "2159.38 亿",
          xbrl.fmt_money(215938000000))
    check(xbrl.fmt_money(4130000000000) == "4.13 万亿", "4.13 万亿",
          xbrl.fmt_money(4130000000000))
    check(xbrl.fmt_pct(0) == "+0.00%", "真的是 0 的时候才显示 0", xbrl.fmt_pct(0))

    # ---------- 6. 合并成行 ----------
    print("\n【6】_merge_rows：以营收为主键，比率与同比一起算出来")
    # 夹具必须走 `_collect` 构造 —— 生产路径里每条期间都带着 tag / rank / filed，
    # 手搓字典会漏掉它们，测出来的是假象（这一版就踩过一次 KeyError）。
    def collect(rows):
        return xbrl._collect({"Revenues": usd(*rows)}, ["Revenues"])

    per = {
        "revenue": collect([
            fact("2025-01-01", "2025-03-31", 200, filed="2025-05-01"),
            fact("2024-01-01", "2024-03-31", 100, filed="2024-05-01"),
        ]),
        "net_income": collect([fact("2025-01-01", "2025-03-31", 50, filed="2025-05-01")]),
        "gross_profit": collect([fact("2025-01-01", "2025-03-31", 120, filed="2025-05-01")]),
        "operating_income": {},
        "rd": {},
    }
    rows = xbrl._merge_rows(per, "quarter", 8)
    check(len(rows) == 2, "两期都出来了", f"{len(rows)} 行")
    r0 = rows[0]
    check(r0["revenue"] == 200 and r0["net_income"] == 50, "期间自动配平（同一 key 合并）")
    check(r0["net_margin"] == 25.0, "净利率 50/200 = 25%", str(r0["net_margin"]))
    check(r0["gross_margin"] == 60.0, "毛利率 120/200 = 60%", str(r0["gross_margin"]))
    check(r0["operating_margin"] is None, "没有营业利润 → None（不是 0）",
          str(r0["operating_margin"]))
    check(r0["yoy_revenue"] == 100.0, "同比 200 vs 100 = +100%", str(r0["yoy_revenue"]))
    check(r0["rd"] is None, "这家公司没报研发 → None")
    check("revenue" in r0["tags"], "记下每个数字来自哪个 tag", str(r0["tags"]))

    # 只有净利润、没有营收的期间不该出现空壳行
    per2 = dict(per, revenue={("2025-01-01", "2025-03-31"): per["revenue"][("2025-01-01", "2025-03-31")]})
    check(all(r["revenue"] for r in xbrl._merge_rows(per2, "quarter", 8)),
          "营收缺失的期间不会产出空壳行")

    # ---------- 7. 分析师：解析与家数 ----------
    print("\n【7】analyst：目标价解析与整数化")
    tp = analyst._target_price({"data": {
        "consensusOverview": {"lowPriceTarget": 275, "highPriceTarget": 465,
                              "priceTarget": 324.2, "buy": 33, "sell": 0, "hold": 0},
        "historicalConsensus": [
            {"x": 100, "y": 198.45,
             "z": {"buy": 40, "hold": 1, "sell": 1, "date": "05/01/2026", "consensus": "Buy"}},
            {"x": 200, "y": 324.2,
             "z": {"buy": 31, "hold": 0, "sell": 0, "date": "10/01/2026", "consensus": "Buy"}},
        ],
    }})
    check(tp["low"] == 275.0 and tp["mean"] == 324.2 and tp["high"] == 465.0,
          "目标价低/均/高都解出来了", f"{tp['low']}/{tp['mean']}/{tp['high']}")
    check(tp["buy"] == 33 and isinstance(tp["buy"], int),
          "家数转成整数（不是 33.0）", repr(tp["buy"]))
    check(tp["count_sum"] == 33, "分布合计 = 33", str(tp["count_sum"]))
    check(tp["as_of"] == "10/01/2026", "时间锚取的是月度序列最新一期", tp["as_of"])
    check("未给该汇总的更新时刻" in tp["as_of_note"],
          "明确说明这个时间锚是替代品")
    check(len(tp["history"]) == 2 and tp["history"][0]["date"] == "05/01/2026",
          "历史序列按时间正序", str([h["date"] for h in tp["history"]]))
    check("不把它标成股价" in tp["value_note"],
          "含义不明的字段如实标注（实测最新一期等于目标价）")

    # ---------- 8. 家数对不上要报出来 ----------
    print("\n【8】_consistency：两个端点不一致时必须报，不许挑一个信")
    same = analyst._consistency({"count_sum": 39}, {"count": 39})
    check(same["consistent"] is True, "一致时说一致", same["note"])
    diff = analyst._consistency({"count_sum": 33}, {"count": 39})
    check(diff["consistent"] is False, "不一致时标 False")
    check("对不上" in diff["note"] and "33" in diff["note"] and "39" in diff["note"],
          "两个数字都出现在说明里", diff["note"][:60])
    check(analyst._consistency({}, {"count": 39})["consistent"] is None,
          "缺一个端点时结论是 None（不知道），不是 True")

    # 评级摘要里抽家数
    rt = analyst._ratings({"data": {
        "meanRatingType": "Buy",
        "ratingsSummary": "Based on 39 analysts offering recommendations for 'NVDA'.",
        "brokerNames": ["A", "B", "C"], "upgradesDowngrades": [],
    }})
    check(rt["count"] == 39, "从摘要文字里抽出家数 39", str(rt["count"]))
    check(rt["mean"] == "Buy" and rt["broker_count"] == 3,
          "评级均值与券商名单分开给", f"{rt['mean']}/{rt['broker_count']}")

    # ---------- 9. 目标价格式化 ----------
    print("\n【9】fmt_target_range：给出区间，并算出它和现价的距离")
    s = analyst.fmt_target_range({"low": 275, "mean": 324.2, "high": 465}, last=217.23)
    check("$275.00 ~ $465.00" in s and "$324.20" in s,
          "区间与均值都在", s)
    check("+49.2%" in s, "算出了均值与现价的距离（只给距离，不给结论）", s)
    s2 = analyst.fmt_target_range({}, last=100)
    check("暂无" in s2, "源站没给目标价时说「暂无」，不编一个", s2)
    s3 = analyst.fmt_target_range({"low": 10, "mean": 20, "high": None}, last=None)
    check("区间不全" in s3, "高低缺一个时不假装区间完整", s3)

    # ---------- 10. 真源冒烟 ----------
    print("\n【10】真源冒烟（--live 才跑）")
    if not LIVE:
        print("   （跳过：加 --live 才打真源）")
    else:
        d = xbrl.get_financials("NVDA", use_cache=False)
        check(d.get("ok") is True, "SEC XBRL 取到 NVDA 财务", str(d.get("error") or ""))
        if d.get("ok"):
            check(len(d["annual"]) >= 3, "至少 3 个年度", f"{len(d['annual'])} 个")
            check(len(d["quarterly"]) >= 3, "至少 3 个单季", f"{len(d['quarterly'])} 个")
            check(all(xbrl._period_kind(r["start"], r["end"]) == "quarter"
                      for r in d["quarterly"]),
                  "全部季度行都真的是单季（没有混入累计值）")
            cc = d.get("cross_check") or {}
            check(cc.get("agree") is True,
                  "SEC 与 Nasdaq 的年度营收交叉验算一致",
                  f"差 {cc.get('diff_pct')}%" if cc.get("checked") else cc.get("note"))
        a = analyst.get_analyst_view("NVDA", use_cache=False)
        check(a.get("ok") is True, "Nasdaq 分析师数据取到", str(a.get("error") or ""))
        if a.get("ok"):
            check(a.get("third_party") is True, "标成第三方观点")
            check((a.get("target_price") or {}).get("mean"),
                  "拿到目标价均值", str((a.get("target_price") or {}).get("mean")))
            check((a.get("ratings") or {}).get("count"),
                  "拿到分析师家数", str((a.get("ratings") or {}).get("count")))
            check("第三方" in (a.get("note") or ""), "note 里标明是第三方观点")

    # ---------- N. 行情面板的字段来源（离线：喂原始行，不走网络） ----------
    # 这一段钉的是「位置对了没有」。腾讯那个接口没有列名，全是按位置取值，
    # 错一位就会把「市净率」显示成「市盈率」—— 数字看着完全正常，没人能发现。
    print("\n【N】行情面板：腾讯补充字段 + 板块中文")
    from core import quotes as Q
    # 用「按索引赋值」而不是手抄一整行原始报文：这个接口没有列名、纯按位置取值，
    # 手抄时空格子的个数差一个，后面每一格的数据就整体错位 —— 而错位之后
    # 数字看着完全正常（市盈率那一格会出现市净率的值），是最难发现的一类错误。
    # 下面的索引就是 `quotes._T_Q` 里声明的那些，值取自 KO 在 2026-10-16 的实测报文。
    f = [""] * 73
    f[0], f[1], f[2] = "200", "可口可乐", "KO.N"
    f[3], f[4], f[5], f[6] = "93.90", "92.00", "92.99", "23085468"
    f[30], f[31], f[32], f[33], f[34] = "2026-10-16 16:04:53", "1.90", "2.07", "93.90", "92.81"
    f[35], f[36], f[37], f[38], f[39] = "USD", "23085468", "2155738439", "0.54", "28.20"
    f[44], f[45], f[46], f[47] = "4011.33851", "4040.09374", "Coca-Cola Company (The)", "3.33"
    f[48], f[49], f[51], f[52] = "94.10", "65.91", "11.18", "2.24"
    f[62], f[63] = "4302549243", "4271925993"
    tq = Q.parse_tencent_batch('v_usKO="' + "~".join(f) + '";').get("KO") or {}
    check(tq.get("last") == 93.90, "最新价", str(tq.get("last")))
    check(tq.get("turnover") == 2155738439.0, "成交额", str(tq.get("turnover")))
    check(tq.get("turnover_rate") == 0.54, "换手率", str(tq.get("turnover_rate")))
    check(tq.get("pe") == 28.20, "市盈率", str(tq.get("pe")))
    check(tq.get("pb") == 11.18, "市净率（不是 30.89 那格）", str(tq.get("pb")))
    check(tq.get("dividend_yield") == 2.24, "股息率", str(tq.get("dividend_yield")))
    check(tq.get("eps") == 3.33, "每股收益", str(tq.get("eps")))
    check(round(tq["last"] / tq["eps"], 2) == tq["pe"],
          "价 / EPS 与 PE 自洽（位置没错位的硬证据）",
          f'{tq["last"]}/{tq["eps"]}={round(tq["last"]/tq["eps"], 2)} vs {tq["pe"]}')
    check(tq.get("mktcap") == 4040.09374, "总市值取 [45]（不是流通市值 [44]）",
          str(tq.get("mktcap")))
    check(tq.get("float_cap") == 4011.33851, "流通市值另存 float_cap",
          str(tq.get("float_cap")))

    check(analyst._zh_sector("Technology") == "科技", "板块中文：Technology → 科技")
    check(analyst._zh_sector("N/A") is None, "N/A 不当成一个板块")
    check(analyst._zh_industry("Semiconductors") == "半导体",
          "行业中文：Semiconductors → 半导体")
    check(analyst._zh_industry(
        "Computer Software: Prepackaged Software") == "计算机软件：套装软件",
        "行业中文：长尾整串匹配")
    # 这条翻译刻意改成「忠实」而不是「好读」：
    # 原先译成「软件（数据与编程）」，读起来像在描述公司的实际业务，
    # 而 Meta / Google 实际是平台与广告公司 —— 用户当场质疑
    # 「你这个行业哪里来的，感觉不太对啊」。
    # 现在按 Nasdaq 原文直译，并在页面上同时给出英文原文 +
    # 「该口径较老，互联网/平台型公司常被归入软件」的说明：
    # 不替源站改写，也不假装这是自家判断。
    check(analyst._zh_industry(
        "Computer Software: Programming, Data Processing") == "计算机软件：编程与数据处理",
        "行业中文：按源站原文直译（不臆测成业务描述）")
    check(analyst._zh_industry("Some Unknown Industry") is None,
          "不认识的行业返回 None（宁可显示英文，也不瞎翻）")

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
