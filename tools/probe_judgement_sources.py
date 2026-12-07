# -*- coding: utf-8 -*-
"""
探两个新维度的数据源（一次性脚本，结论写进 README 后可留着复查）。

要回答的问题是：「这只股票该不该买」这种问题，如果要给**判断材料**而不是结论，
材料从哪来。用户点名的维度是：现价 / 多空双方看法 / 营收利润 / 华尔街报价。

现价已经有了。剩下三个：

  A. **营收利润** —— 优先 SEC XBRL（`companyfacts`）。理由：项目本来就在拉 SEC，
     不引入新依赖，而且它是**原始申报数据**，比任何二手财经站的加总都可信。
     要探的是：字段名怎么找、能不能区分季度/年度、能拿多少期。
  B. **华尔街看法** —— Nasdaq 的 analyst 端点。要探的是：有没有评级分布、
     有没有目标价低/均/高、有没有分析师家数、有没有更新时间。
  C. 顺带确认这些端点在国内直连能不能通（Nasdaq 通常要走代理）。

跑法：
    ./.venv/Scripts/python.exe tools/probe_judgement_sources.py NVDA
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import http  # noqa: E402

TICKER = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()
UA_JSON = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.nasdaq.com",
    "Referer": f"https://www.nasdaq.com/market-activity/stocks/{TICKER.lower()}",
}


def hr(t):
    print("\n" + "=" * 70)
    print(f"  {t}")
    print("=" * 70)


def brief(obj, n: int = 700):
    s = json.dumps(obj, ensure_ascii=False, indent=1)
    print(s[:n] + ("\n  …（已截断）" if len(s) > n else ""))


# ---------------------------------------------------------------- A. SEC XBRL
def probe_sec_financials():
    hr("A. SEC XBRL companyfacts（营收 / 净利润 的原始来源）")
    # 先要 CIK
    try:
        from core import edgar_client
        cik = edgar_client.get_cik(TICKER)
    except Exception as exc:                                  # noqa: BLE001
        print(f"  ❌ 拿 CIK 失败：{type(exc).__name__} {exc}")
        return
    print(f"  CIK = {cik}")

    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
    d = http.safe_json(url, headers={"User-Agent": http.USER_AGENT}, timeout=25,
                       overseas=True, retries=1)
    if not isinstance(d, dict):
        print("  ❌ companyfacts 没取到")
        return

    facts = (d.get("facts") or {})
    print(f"  taxonomy: {list(facts)}")
    gaap = facts.get("us-gaap") or {}
    print(f"  us-gaap 概念数: {len(gaap)}")

    # 我们关心的概念，按优先级找第一个存在的
    wants = {
        "营收": ["RevenueFromContractWithCustomerExcludingAssessedTax",
                 "RevenueFromContractWithCustomerIncludingAssessedTax",
                 "Revenues", "SalesRevenueNet"],
        "净利润": ["NetIncomeLoss", "ProfitLoss"],
        "营业利润": ["OperatingIncomeLoss"],
        "毛利": ["GrossProfit"],
        "研发费用": ["ResearchAndDevelopmentExpense"],
    }
    for label, cands in wants.items():
        hit = next((c for c in cands if c in gaap), None)
        if not hit:
            print(f"  ✗ {label}: 一个候选都没有 → {cands[:2]}…")
            continue
        units = gaap[hit].get("units") or {}
        unit = "USD" if "USD" in units else next(iter(units), "")
        rows = units.get(unit) or []
        # 分类：年度（form 10-K，fp FY，起止约 365 天）/ 季度（10-Q）
        annual = [r for r in rows if r.get("form") == "10-K" and r.get("fp") == "FY"]
        quarter = [r for r in rows if r.get("form") == "10-Q"]
        print(f"  ✓ {label}: {hit}")
        print(f"     单位={unit} 共 {len(rows)} 条 | 10-K/FY {len(annual)} 条"
              f" | 10-Q {len(quarter)} 条")
        if annual:
            last = annual[-3:]
            for r in last:
                print(f"     · 年度 {r.get('end')}  {r.get('val'):,}"
                      f"  (fy={r.get('fy')} filed={r.get('filed')})")
        if quarter:
            last = quarter[-3:]
            for r in last:
                print(f"     · 季度 {r.get('start')}→{r.get('end')}"
                      f"  {r.get('val'):,}  (filed={r.get('filed')})")

    print("\n  结论：companyfacts 一次请求就能同时拿到多年年度 + 多季季度，"
          "且带 filed 日期（可判断数据新旧）。")


# ------------------------------------------------- B. Nasdaq 分析师看法
def probe_nasdaq_analyst():
    hr("B. Nasdaq 分析师评级 / 目标价")
    urls = {
        "targetprice": f"https://api.nasdaq.com/api/analyst/{TICKER}/targetprice",
        "ratings": f"https://api.nasdaq.com/api/analyst/{TICKER}/ratings",
        "earnings-forecast": f"https://api.nasdaq.com/api/analyst/{TICKER}/earnings-forecast",
    }
    for name, u in urls.items():
        d = http.safe_json(u, headers=UA_JSON, timeout=20, overseas=True, retries=1)
        if d is None:
            print(f"\n  ✗ {name}: 取不到")
            continue
        data = d.get("data")
        print(f"\n  ✓ {name}  data 顶层键 = "
              f"{list(data) if isinstance(data, dict) else type(data).__name__}")
        brief(d, 900)


# --------------------------------------------- C. 备用：财报数字的二手来源
def probe_alt_financials():
    hr("C. 备用源：Nasdaq 的营收/利润（万一 SEC 概念对不上）")
    u = (f"https://api.nasdaq.com/api/company/{TICKER}/financials"
         f"?frequency=1&type=income-statement")
    d = http.safe_json(u, headers=UA_JSON, timeout=20, overseas=True, retries=1)
    if d is None:
        print("  ✗ 取不到")
        return
    data = d.get("data") or {}
    print(f"  顶层键 = {list(data)}")
    rows = ((data.get("incomeStatementTable") or {}).get("rows")) or []
    print(f"  行数 = {len(rows)}")
    if rows:
        print(f"  列   = {list(rows[0])}")
        for r in rows[:9]:
            print("   ·", {k: r[k] for k in list(r)[:5]})


if __name__ == "__main__":
    print(f"标的：{TICKER}")
    probe_sec_financials()
    probe_nasdaq_analyst()
    probe_alt_financials()
    hr("可用的直连情况")
    print("  selfcheck:", json.dumps(http.selfcheck(), ensure_ascii=False, indent=1))
