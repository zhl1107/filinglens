"""
工具层回归测试 —— 每个工具都**打真源**，断言的是「数据自洽 + 合规硬约束」。

为什么断言自洽而不是断言具体数字
--------------------------------
写死「NVDA 是 217.23」第二天就会红，这种测试没人会去修，最后被整体注释掉。
所以这里断言的是**不随时间变、但一错就一定错**的性质：

  · 区间涨跌幅必须能由「起止价」重算出来（口径错、单位错都会在这里露馅）
  · 「还有几天」必须等于日期差（差一天就是日期解析或时区出了问题）
  · 上次财报日期必须都在过去（拿未来日期当历史，说明字段取错了）
  · 公司概况里**不能出现目标价**（这是合规要求，不是数据问题）

另外一类断言针对的是「工具层最容易犯的错」：信封字段缺失、未知工具抛异常、
参数多了就崩 —— 这些不测的话，问答链路上线就会 500。

跑法（需要联网，并且 Nasdaq 走本机代理）：
    ./.venv/Scripts/python.exe tools/test_stock_tools.py [TICKER]
"""

from __future__ import annotations

import re
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import stock_tools as st  # noqa: E402

TICKER = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()

PASS = 0
FAIL = 0

# 信封必须齐的八个字段。少一个，前端/agent 就得写防御代码。
ENVELOPE_KEYS = {"ok", "tool", "args", "data", "text", "source", "as_of", "note"}


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"✅ {label}" + (f"：{extra}" if extra else ""))
    else:
        FAIL += 1
        print(f"❌ {label}" + (f"：{extra}" if extra else ""))
    return ok


def main() -> int:
    print("=" * 68)
    print(" 工具层回归测试（打真源）")
    print("=" * 68)

    # ---------- 1. 格式化函数 ----------
    print("\n【1】金额 / 百分比格式化")
    check(st.money(-4.07) == "-$4.07", "负号在货币符号前面", st.money(-4.07))
    check(st.money(217.2345) == "$217.23", "四舍五入到分", st.money(217.2345))
    check(st.money(5235243000000, 0) == "$5,235,243,000,000", "大额带千分位")
    check(st.money(None) == "—", "缺失值给占位符而不是 'None'")
    check(st.pct(1.414) == "+1.41%", "正数带 +", st.pct(1.414))
    check(st.pct(-1.836) == "-1.84%", "负数带 -", st.pct(-1.836))
    # _num 要能吃下 Nasdaq 那种带 $ 和千分位的字符串
    check(st._num("$1,878,887,760,000") == 1878887760000.0, "_num 解析带 $ 和逗号")
    check(st._num("-1.84%") == -1.84, "_num 解析带百分号")
    check(st._num("N/A") is None, "_num 把 N/A 当缺失")

    # ---------- 2. 工具注册表 ----------
    print("\n【2】工具注册表")
    spec_names = {s["function"]["name"] for s in st.TOOL_SPECS}
    check(spec_names == set(st.TOOL_IMPL), "schema 与实现一一对应",
          f"spec={sorted(spec_names)} impl={sorted(st.TOOL_IMPL)}")
    for s in st.TOOL_SPECS:
        f = s["function"]
        if not (f.get("name") and f.get("description") and "parameters" in f):
            check(False, f"schema 完整：{f.get('name')}")
            break
    else:
        check(True, "每个工具都有 name / description / parameters")

    bad = st.call_tool("no_such_tool", {})
    check(bad["ok"] is False and "no_such_tool" in bad["text"],
          "未知工具不抛异常，返回说明", bad["text"][:40])
    check(set(bad) == ENVELOPE_KEYS, "未知工具的返回也满足信封契约")

    # 参数多了不能被原样塞进函数里
    extra_args = st.call_tool("search_kb", {"query": "前复权", "不存在的参数": 1})
    check(extra_args["ok"] is True, "多余参数被过滤掉而不是报错")

    # ---------- 3. 知识库检索工具（无需联网） ----------
    print("\n【3】search_kb：本地知识库")
    kb_env = st.call_tool("search_kb", {"query": "20-F 是什么"})
    check(set(kb_env) == ENVELOPE_KEYS, "信封字段齐全", str(sorted(kb_env)))
    check(kb_env["ok"] and "20-F" in kb_env["text"], "命中 20-F 词条")
    check(kb_env["source"] == "local-kb", "标了来源", kb_env["source"])

    # ---------- 4. 报价（新浪，走本机直连） ----------
    print(f"\n【4】get_quote：{TICKER} 的报价")
    q = st.call_tool("get_quote", {"ticker": TICKER})
    print("    " + q["text"])
    check(set(q) == ENVELOPE_KEYS, "信封字段齐全")
    check(q["ok"] is True, "取到了可信报价", q.get("note", "")[:50])
    if q["ok"]:
        d = q["data"]
        check(isinstance(d.get("last"), (int, float)) and d["last"] > 0,
              "最新价是正数", str(d.get("last")))
        check(d.get("verified") is True, "通过了独立锚点校验")
        check(d.get("market", {}).get("state") in
              ("pre", "open", "post", "closed", "weekend", "unknown"),
              "交易时段状态合法", str(d.get("market", {}).get("state")))
        # 收盘价与昨收/盘后基准必须能对上：|last - preclose| 得能解释 change
        if d.get("preclose") and d.get("change") is not None:
            gap = abs(d["last"] - d["preclose"] - d["change"])
            check(gap < 0.02, "涨跌额与收盘/昨收自洽", f"差 {gap:.4f}")
        check("%" in q["text"], "文本里带涨跌幅")
        check("$" in q["text"], "文本里带价格")

    # ---------- 5. 区间行情 ----------
    print(f"\n【5】get_price_range：{TICKER} 近 3 个月")
    r = st.call_tool("get_price_range", {"ticker": TICKER, "period": "3m"})
    print("    " + r["text"])
    check(r["ok"] is True, "取到了区间行情")
    if r["ok"]:
        d = r["data"]
        # 独立重算涨跌幅：口径错（比如拿复权价除以未复权价）会在这里露馅
        want = (d["end_close"] - d["start_close"]) / d["start_close"] * 100
        check(abs(want - d["change_pct"]) < 0.05,
              "涨跌幅与起止价自洽", f"重算 {want:.3f}% vs 报 {d['change_pct']}%")
        check(d["high"] >= d["low"] > 0, "最高 >= 最低 > 0",
              f"{d['high']} / {d['low']}")
        check(d["high"] >= max(d["start_close"], d["end_close"]) - 0.01,
              "区间最高不低于起止价之一")
        check(d["bars"] >= 20, "根数够多（防残缺缓存）", str(d["bars"]))
        check(d["start_date"] <= d["end_date"], "起止日期顺序正确",
              f"{d['start_date']} → {d['end_date']}")
        # 非法 period 要落到默认值而不是报错
        r2 = st.call_tool("get_price_range", {"ticker": TICKER, "period": "9z"})
        check(r2["ok"] and r2["data"]["period"] == "3m", "非法 period 落到默认 3m")

    # ---------- 6. 公司概况（含合规硬约束） ----------
    print(f"\n【6】get_profile：{TICKER} 概况")
    p = st.call_tool("get_profile", {"ticker": TICKER})
    print("    " + p["text"])
    # 这一节分两种情形，都是**正常**的：
    #   A. 源站正常 → 字段齐全；
    #   B. 源站抽风 → ok 必须为 False、text 必须说清原因。
    # 实测这套海外接口（要走代理）整体是不稳定的：info 与 summary 两个端点
    # 都会间歇性失败，而 summary 是「行业 / 市值 / 均量」唯一的来源
    # （连续探测 4 次里失败 2 次）。
    # 关键在于**两种情形都必须自洽**：不许出现「一半字段 + ok=True + 什么都不说」。
    # 早先的断言写的是 `bool(d.get("sector"))`，于是源站一抽风测试就红，
    # 而真正该防的「安静降级」反倒没人管。
    if p["ok"]:
        d = p["data"]
        check(bool(d.get("name")), "有公司全名", str(d.get("name")))
        check(bool(d.get("exchange")), "有交易所", str(d.get("exchange")))
        if d.get("sector"):
            check(bool(d.get("industry")), "有行业", f"{d.get('sector')}/{d.get('industry')}")
        else:
            check(p.get("degraded") == "nasdaq-summary" and "没返回" in (p.get("note") or ""),
                  "行业缺失时如实告知（不静默降级）", str(p.get("note"))[:60])
        # ★ 合规硬约束：本项目不给目标价，所以即使上游有 OneYrTarget 也不能透出
        keys = " ".join(d.keys()).lower()
        check("target" not in keys and "目标" not in keys,
              "概况里不透出任何目标价字段（合规要求）", str(sorted(d.keys())))
        check(all("target" not in str(v).lower() for v in d.values()),
              "值里也不含目标价字样")
    else:
        check("没取到" in p["text"] and bool(p.get("note")),
              "源站整个不可用时，如实说「没取到」并给原因", p["note"])
        print("    （源站不可用，跳过字段断言）")

    # ---------- 7. 下次财报日期 ----------
    print(f"\n【7】get_next_earnings：{TICKER} 财报节奏")
    e = st.call_tool("get_next_earnings", {"ticker": TICKER})
    print("    " + e["text"])
    check(e["ok"] is True, "接口调用成功")
    d = e["data"]
    check("probed_days" in d, "回报实际探测了多少个交易日", str(d.get("probed_days")))
    check(isinstance(d.get("recent"), list), "带上了历史发布日")
    if d.get("next"):
        n = d["next"]
        nd = date.fromisoformat(n["date"])
        check(nd > date.today(), "预告日期在未来", n["date"])
        want = (nd - date.today()).days
        check(d.get("days_until") == want, "「还有几天」与日期差一致",
              f"报 {d.get('days_until')}，重算 {want}")
        check(n.get("when") in ("盘前", "盘后", "未标注"), "发布了时段标注", str(n.get("when")))
        check(n.get("weekday") in list("一二三四五六日"), "星期几正确", str(n.get("weekday")))
    else:
        check("暂未查到" in e["text"], "查不到时如实说明而不是猜日期")
    # 历史日期必须都是过去 —— 取错字段最常见的结果就是把未来日期当历史
    for row in d.get("recent") or []:
        try:
            rd = datetime.strptime(row["reported"], "%m/%d/%Y").date()
        except (ValueError, TypeError, KeyError):
            continue
        if rd >= date.today():
            check(False, "历史发布日都在过去", f"{row.get('reported')} 不在过去")
            break
    else:
        check(True, "历史发布日都在过去", f"{len(d.get('recent') or [])} 条")
    # 这条断言以前是「note 里必须有『预告』二字」，它默认了**这只票此刻一定能查到**
    # 未来 45 天内的预告。而 Nasdaq 日历只覆盖约 1~2 个月，财报刚过就查不到 ——
    # 实测 2026-10-20 的 NVDA 就是这种情况，于是断言红了。
    # 但「查不到」恰恰是设计要的行为（不按去年同期去猜），所以两种结果都得算对：
    #   查得到 → 必须标明这只是网站预告、可能改期；
    #   查不到 → 必须如实说查不到，且**不能**凭空给一个日期。
    #
    # 注意取值路径：日期在 `data["next"]["date"]`，不是 `data["date"]`。
    # 上一版写成 `d.get("date")`，于是「查得到」时也走进了「查不到」的分支，
    # 断言信息里明明印着 2026-11-18 却说「不编日期」—— 一红一绿都是假象。
    _next = d.get("next") or {}
    if _next.get("date"):
        check("预告" in e["note"], "查到时注明「这是预告、可能改期」", e["note"][:40])
        check(_next.get("date") != "", "查到的日期确实在 next.date 里", _next.get("date"))
    else:
        check("暂未查到" in e["text"],
              "查不到时不编日期，只如实说明", e["text"][:50])

    # 第二次调用必须命中缓存（否则每次提问都要扫一遍日历）
    import time as _t

    t0 = _t.time()
    e2 = st.call_tool("get_next_earnings", {"ticker": TICKER})
    dt2 = _t.time() - t0
    check(e2.get("cached") is True and dt2 < 1.0,
          "第二次调用走缓存，秒回", f"{dt2:.2f}s cached={e2.get('cached')}")
    check((e2["data"] or {}).get("next") == (d or {}).get("next"),
          "缓存返回的结论与首次一致")

    # ---------- 8. 排行榜 ----------
    print("\n【8】get_ranking：成交额榜")
    rk = st.call_tool("get_ranking", {"sort": "turnover", "limit": 5})
    check(rk["ok"] is True, "取到了榜单")
    if rk["ok"]:
        rows = rk["data"]["rows"]
        check(len(rows) > 0, "榜单非空", f"{len(rows)} 行")
        usable = any((x.get("turnover") or 0) > 0 for x in rows)
        check(usable == rk["data"]["metric_available"],
              "metric_available 与实际数据一致", str(rk["data"]["metric_available"]))
        if not usable:
            check("原始顺序" in rk["text"] or "不构成排名" in rk["text"],
                  "指标不可用时明确说明不构成排名", rk["text"][:50])

    # ---------- 9. 按名称解析代码 ----------
    print("\n【9】search_symbols：把公司名解析成代码")
    for kw, want in (("英伟达", "NVDA"), ("NVDA", "NVDA"), ("nvidia", "NVDA")):
        s = st.call_tool("search_symbols", {"keyword": kw})
        top = (s["data"].get("results") or [{}])[0].get("ticker") if s["ok"] else None
        check(top == want, f"「{kw}」→ {want}", f"实际 {top}")
    s = st.call_tool("search_symbols", {"keyword": "zzzz不存在的公司"})
    check(s["ok"] is True and s["data"]["results"] == [],
          "查不到时返回空列表而不是报错")

    # ---------- 10. 披露差异：慢的走后台 ----------
    print(f"\n【10】get_filing_changes：{TICKER}")
    fc = st.call_tool("get_filing_changes", {"ticker": TICKER})
    print("    " + fc["text"])
    check(set(fc) == ENVELOPE_KEYS, "信封字段齐全")
    if fc["data"].get("status") == "running":
        check(fc["ok"] is False, "没缓存时如实回报「分析中」，不假装有结果")
        # 两种文案（刚起任务 / 已在跑）都要能让人知道「等会儿再问」，
        # 所以断言共同语义，不锁具体措辞
        check("再问" in fc["text"], "告知用户稍后再问", fc["text"][:50])
    else:
        check(fc["ok"] is True and fc["data"].get("available") is True,
              "有缓存时直接给结论")
        check(bool(fc["data"].get("stats")), "带差异统计")
        check(fc["data"].get("older_filed") and fc["data"].get("newer_filed"),
              "带两份文件的提交日", f"{fc['data'].get('older_filed')} → {fc['data'].get('newer_filed')}")

    # 直接跑一次完整分析（SEC 原文有本地缓存，通常十几秒），验证「缓存后就能答」
    print(f"    （正在补一次完整分析：{TICKER}，拉 SEC + 逐句对齐…）")
    payload = st.analyze_filing(TICKER)
    check("stats" in payload or payload.get("reason") == "no_filing",
          "analyze_filing 返回统计或明确的无可比原因",
          payload.get("reason") or f"{payload.get('stats', {}).get('modified')} 条改动")
    fc2 = st.call_tool("get_filing_changes", {"ticker": TICKER})
    if payload.get("reason") == "no_filing":
        check(fc2["data"].get("available") is False, "无可比年报时如实说明")
    else:
        check(fc2["ok"] is True and fc2["data"].get("available") is True,
              "缓存后立刻能答")
        check(fc2["data"]["stats"].get("old_total", 0) > 0,
              "统计里有句数", str(fc2["data"]["stats"]))
        check("中性" in fc2["note"], "提醒「披露变化本身中性，不是利好利空」")

        # ---- 相似度的量纲（踩过一次的坑）----
        # 底层 filing_diff 给的是 0~1 的小数，工具层必须换算成百分数。
        # 只断言「0~100 之间」是拦不住的（0.35 也在范围内），所以用**独立重算**：
        # 拿原始值 ×100 与工具报出来的值比。差 100 倍会立刻暴露。
        raws = payload.get("modified") or []
        got = (fc2["data"].get("highlights") or [{}])[0].get("similarity_pct")
        if raws and got is not None:
            raw = raws[0].get("similarity")
            check(abs(got - float(raw) * 100) < 0.02,
                  "相似度已换算成百分数（与原值 ×100 一致）", f"原值 {raw} → 报 {got}%")
            check(got > 1, "没有把 0~1 的小数直接当成百分数", f"{got}%")

        # ---- as_of 的语义：所有工具里只能表示「取数时刻」----
        # 曾经在差异工具里把它改成「两份财报的提交日」，前端那行
        # 「取数于 2025-04-17 / 2026-0…」就成了一句错话。
        check(re.match(r"^\d{4}-\d{2}-\d{2}T", fc2["as_of"] or "") is not None,
              "as_of 是取数时刻的 ISO 时间戳，不是业务日期", str(fc2["as_of"]))
        check("相似度" not in (fc2["as_of"] or ""), "as_of 里没有混入业务数据")

    # ---------- 11. no_filing 的降级 ----------
    print("\n【11】拿 ETF / 无年报的标的试降级路径")
    etf = st.call_tool("get_filing_changes", {"ticker": "SPY"})
    check(set(etf) == ENVELOPE_KEYS, "信封字段齐全")
    check(etf["ok"] is False, "不假装有结果（后台分析中）")

    print("\n" + "=" * 68)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 68)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
