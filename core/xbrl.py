# -*- coding: utf-8 -*-
"""
财务基本面：营收 / 净利润 / 毛利 / 营业利润 / 研发 —— 取自 **SEC XBRL 原始申报**。

为什么用 SEC XBRL 而不是财经站的「利润表」
--------------------------------------
做「该不该买」的判断材料时，第一个维度就是「这公司到底挣多少钱、在变好还是变差」。
这一项有二手来源（Nasdaq 的 income-statement 端点就很好用），但它有两个问题：

  · 它是**别人加总好的**，口径调整过，你没法回到原始申报去核对；
  · 数字对不上时，你没有第二个东西可以拿来判谁错。

`data.sec.gov/api/xbrl/companyfacts/CIK##########.json` 是**公司自己申报的
XBRL 原始事实**（tag → 期间 → 值 → 出自哪份申报）。这个项目本来就在拉 SEC，
不引入新依赖，而且它天然就是「可查证」的 —— 每个数字都能说出它出自哪份文件。
两个来源都取，还能互相验算（见下面「双源交叉验算」）。

三个必须挡的坑（都是实测出来的）
------------------------------
1. **同一个概念要跨多个 tag 合并。** 公司改过 tag 名是常态。实测 NVDA：
   `RevenueFromContractWithCustomerExcludingAssessedTax` 有年报（28 条）
   **但一条季度都没有**；季度营收全挂在老的 `Revenues` 下（174 条）。
   只看第一个命中的概念 → 「有年报没季度」，同比环比全算不出来。
   所以这里是**候选 tag 列表 + 按期间合并**，不是「找到第一个就用」。

2. **必须按持续天数区分「单季」和「累计」。** 10-Q 里同时申报单季和年初至今：
   实测 NVDA `2026-01-26→2026-04-26`（90 天，单季 816 亿）和
   `2026-01-26→2026-07-26`（181 天，**半年累计** 1778 亿）。
   按日期倒序取最新一条会拿到累计值，把它当单季去做同比 —— 数字能算出来、
   看着也像真的，但完全是错的。所以这里按天数分类（90/181/272/365），
   **认不出时长的一律丢掉**（宁可少给，不给错）。

3. **同一期在多次申报里重复出现。** `2025-01-26` 这一期在 fy2025 和 fy2026
   两份 10-K 里都有。正常值相同，但重述时不同。规则：同期间取 `filed` 最新的
   （后申报的覆盖先申报的）；不同 tag 之间按候选优先级取（更具体的现代 tag 优先，
   它缺的期间由老 tag 补）。

双源交叉验算
------------
拿 Nasdaq 的利润表对一遍最新年度营收。对不上就在 note 里挑明 ——
两个来源不一致时，**把分歧说出来比挑一个信要诚实得多**。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date
from pathlib import Path

from core import edgar_client, http

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = PROJECT_ROOT / "data" / "xbrl"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# 财务数据一个季度才变一次，缓存可以给得很长
_TTL = 12 * 3600

# 候选 tag，**顺序即优先级**。越靠前越具体（现代准则），
# 但它没覆盖的期间会由后面的老 tag 补上 —— 见开头坑 1。
_CONCEPTS: dict[str, list[str]] = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
    ],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"],
    "operating_income": ["OperatingIncomeLoss"],
    "gross_profit": ["GrossProfit"],
    "rd": ["ResearchAndDevelopmentExpense"],
}

_LABEL = {
    "revenue": "营收",
    "net_income": "净利润",
    "operating_income": "营业利润",
    "gross_profit": "毛利",
    "rd": "研发费用",
}

# 期间时长 → 类型。容忍度给得宽（各家财年天数有差），
# 但**认不出的直接丢**：把 181 天当单季用的后果比少一行数据严重得多。
_PERIOD_RANGES = [
    ("quarter", 75, 105),
    ("half", 165, 195),
    ("nine", 255, 285),
    ("year", 345, 380),
]

_MEM_LOCK = threading.Lock()
_MEM: dict[str, tuple[float, dict]] = {}


def _period_kind(start: str, end: str) -> str | None:
    """按持续天数判断这是单季 / 半年 / 前三季 / 全年；认不出返回 None。"""
    try:
        a = date.fromisoformat(start)
        b = date.fromisoformat(end)
    except (TypeError, ValueError):
        return None
    days = (b - a).days
    for kind, lo, hi in _PERIOD_RANGES:
        if lo <= days <= hi:
            return kind
    return None


def _collect(gaap: dict, concepts: list[str]) -> dict[tuple[str, str], dict]:
    """
    把若干候选 tag 合并成「按期间索引」的一张表。

    同一期间出现多次时：**先比 tag 优先级（靠前的赢），再比申报日期（新的赢）**。
    后一条是给重述留的 —— 同一份数据被改过，该用新版本。
    """
    out: dict[tuple[str, str], dict] = {}
    for rank, tag in enumerate(concepts):
        node = gaap.get(tag)
        if not isinstance(node, dict):
            continue
        for unit, rows in (node.get("units") or {}).items():
            if unit != "USD":
                continue                       # 只认美元单位，别的币种另说
            for r in rows or []:
                start, end = r.get("start"), r.get("end")
                if not start or not end:
                    continue                   # 时点型事实（如资产总额），不是流量
                try:
                    val = float(r["val"])
                except (KeyError, TypeError, ValueError):
                    continue
                key = (start, end)
                cur = out.get(key)
                filed = str(r.get("filed") or "")
                if cur is None or rank < cur["rank"] or (
                        rank == cur["rank"] and filed > cur["filed"]):
                    out[key] = {
                        "start": start, "end": end, "val": val, "rank": rank,
                        "tag": tag, "form": r.get("form") or "", "filed": filed,
                        "fy": r.get("fy"), "fp": r.get("fp") or "",
                    }
    return out


def _index_by_kind(periods: dict[tuple[str, str], dict], kind: str) -> list[dict]:
    """挑出某一类期间（单季 / 全年），按结束日倒序。"""
    rows = [p for p in periods.values()
            if _period_kind(p["start"], p["end"]) == kind]
    rows.sort(key=lambda x: x["end"], reverse=True)
    return rows


def _yoy(rows: list[dict], i: int) -> float | None:
    """
    同比：找「结束日大约一年前」的那一期。

    为什么不按「列表里第 5 个」取：缺期是常态（公司改过财年、某季没申报），
    按位置取会静默取错一期，而按日期找至少能发现「找不到」。
    """
    if i >= len(rows):
        return None
    cur = rows[i]
    try:
        target = date.fromisoformat(cur["end"])
    except ValueError:
        return None
    for r in rows[i + 1:]:
        try:
            d = date.fromisoformat(r["end"])
        except ValueError:
            continue
        gap = (target - d).days
        if 350 <= gap <= 380:
            if not r["val"]:
                return None
            return round((cur["val"] - r["val"]) / abs(r["val"]) * 100, 2)
        if gap > 380:
            break                              # 已经翻过一年还没找到 → 就是没有
    return None


def _pct(a, b) -> float | None:
    """a / b 的百分数，b 为 0 或缺失时返回 None（不做除零兜底，不猜）。"""
    if a is None or not b:
        return None
    return round(a / b * 100, 2)


def _merge_rows(per_concept: dict[str, dict], kind: str, limit: int) -> list[dict]:
    """
    把各概念按期间合成一行行的「财报摘要」。

    以**营收**那一列为主键：一家公司可以没有研发费用，但不可能没有营收。
    营收缺失的期间直接不出现（避免出现一行全是 None 的空壳）。
    """
    rev = _index_by_kind(per_concept.get("revenue") or {}, kind)[:max(limit * 2, 12)]
    idx = {c: {(p["start"], p["end"]): p
               for p in (per_concept.get(c) or {}).values()}
           for c in per_concept}

    out: list[dict] = []
    for rank, r in enumerate(rev):
        key = (r["start"], r["end"])
        row: dict = {
            "start": r["start"], "end": r["end"],
            "period": _period_label(kind, r),
            "revenue": r["val"],
            "filed": r["filed"],
            "form": r["form"],
            "tags": {"revenue": r["tag"]},
        }
        for c in ("net_income", "operating_income", "gross_profit", "rd"):
            hit = (idx.get(c) or {}).get(key)
            row[c] = hit["val"] if hit else None
            if hit:
                row["tags"][c] = hit["tag"]

        row["gross_margin"] = _pct(row.get("gross_profit"), row["revenue"])
        row["operating_margin"] = _pct(row.get("operating_income"), row["revenue"])
        row["net_margin"] = _pct(row.get("net_income"), row["revenue"])

        row["yoy_revenue"] = _yoy(rev, rank)
        ni_rows = _index_by_kind(per_concept.get("net_income") or {}, kind)
        ni_pos = next((i for i, x in enumerate(ni_rows)
                       if (x["start"], x["end"]) == key), None)
        row["yoy_net_income"] = _yoy(ni_rows, ni_pos) if ni_pos is not None else None
        out.append(row)
        if len(out) >= limit:
            break
    return out


def _period_label(kind: str, r: dict) -> str:
    """给人看的期间标签。年度用财年结束日，季度用 FY 内第几季不好推，就用区间。"""
    if kind == "year":
        return f"FY{str(r['end'])[:4]}（截至 {r['end']}）"
    return f"{r['start']} → {r['end']}"


# ---------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------

def _facts_url(cik: int) -> str:
    return f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"


def _nasdaq_income(ticker: str) -> dict | None:
    """
    Nasdaq 的利润表 —— 只用来**交叉验算**最新年度营收，不作为主来源。

    实测它的单位是**千美元**（`$215,938,000` = 2159.38 亿），
    换算时不能搞错，否则验算会全线报假警。
    """
    d = http.safe_json(
        f"https://api.nasdaq.com/api/company/{ticker}/financials"
        f"?frequency=1&type=income-statement",
        headers={
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.nasdaq.com",
            "Referer": f"https://www.nasdaq.com/market-activity/stocks/{ticker.lower()}",
        },
        timeout=20, overseas=True, retries=1,
    )
    rows = (((d or {}).get("data") or {}).get("incomeStatementTable") or {}).get("rows") or []
    for r in rows:
        if str(r.get("value1") or "").strip().lower() == "total revenue":
            v = str(r.get("value2") or "").replace("$", "").replace(",", "").strip()
            try:
                return {"total_revenue": float(v) * 1000}   # 千美元 → 美元
            except ValueError:
                return None
    return None


def _cross_check(ticker: str, latest_year: dict | None) -> dict:
    """拿 Nasdaq 的年度营收对一遍 SEC 的。对不上就把分歧原样说出来。"""
    if not latest_year:
        return {}
    alt = _nasdaq_income(ticker)
    if not alt:
        return {"checked": False, "note": "Nasdaq 利润表没取到，未做交叉验算"}
    sec_v = latest_year["revenue"]
    ns_v = alt["total_revenue"]
    if not ns_v:
        return {"checked": False, "note": "Nasdaq 利润表没有营收行"}
    diff = abs(sec_v - ns_v) / abs(ns_v) * 100
    return {
        "checked": True,
        "sec": sec_v,
        "nasdaq": ns_v,
        "diff_pct": round(diff, 2),
        "agree": diff <= 1.0,
        "note": (f"最新年度营收：SEC 申报 {sec_v:,.0f} vs Nasdaq 利润表 {ns_v:,.0f}"
                 f"（差 {diff:.2f}%）" + ("，一致。" if diff <= 1.0 else
                 "，**两个来源不一致** —— 以 SEC 原始申报为准，并请自行核对。")),
    }


def _build(ticker: str) -> dict:
    out: dict = {
        "ok": False, "ticker": ticker, "source": "SEC XBRL（公司原始申报）",
        "unit": "USD", "annual": [], "quarterly": [],
    }
    cik = None
    try:
        cik = edgar_client.get_cik(ticker)
    except Exception as exc:                          # noqa: BLE001
        out["error"] = f"拿不到 CIK（可能不是 SEC 申报主体）：{type(exc).__name__}"
        return out
    if not cik:
        out["error"] = "SEC 里没有这个代码的 CIK —— 大概率是 ETF / 指数 / OTC 标的"
        return out
    out["cik"] = cik

    d = http.safe_json(_facts_url(cik), headers={"User-Agent": http.USER_AGENT},
                       timeout=40, overseas=True, retries=1)
    if not isinstance(d, dict):
        out["error"] = "SEC XBRL companyfacts 取不到（网络或代理问题）"
        return out

    gaap = ((d.get("facts") or {}).get("us-gaap")) or {}
    if not gaap:
        out["error"] = "这份 companyfacts 里没有 us-gaap 事实"
        return out

    per_concept: dict[str, dict] = {}
    missing: list[str] = []
    for c, tags in _CONCEPTS.items():
        have = [t for t in tags if t in gaap]
        if not have:
            missing.append(_LABEL[c])
            per_concept[c] = {}
            continue
        per_concept[c] = _collect(gaap, have)

    if not per_concept.get("revenue"):
        out["error"] = "SEC 数据里找不到营收（候选 tag 都不存在）"
        out["missing"] = missing
        return out

    annual = _merge_rows(per_concept, "year", 6)
    quarterly = _merge_yearly_and_quarterly(per_concept)

    out.update({
        "ok": True,
        "annual": annual,
        "quarterly": quarterly,
        "missing": missing,
        "latest_filed": annual[0]["filed"] if annual else "",
        "cross_check": _cross_check(ticker, annual[0] if annual else None),
        "as_of": time.time(),
        "note": ("数字来自公司在 SEC 的 XBRL 原始申报（不是二手加总），"
                 "每个期间的 tag 名都附在 tags 字段里可直接核对。"
                 "单季与「年初至今累计」已按持续天数分开，累计值不会被当成单季。"),
    })
    return out


def _merge_yearly_and_quarterly(per_concept: dict) -> list[dict]:
    """季度行 + 环比（找上一个单季），单独抽出来让主流程干净些。"""
    rows = _merge_rows(per_concept, "quarter", 8)
    all_q = _index_by_kind(per_concept.get("revenue") or {}, "quarter")
    for row in rows:
        key = (row["start"], row["end"])
        pos = next((i for i, x in enumerate(all_q)
                    if (x["start"], x["end"]) == key), None)
        if pos is None or pos + 1 >= len(all_q):
            row["qoq_revenue"] = None
            continue
        prev = all_q[pos + 1]
        gap = (date.fromisoformat(row["end"]) - date.fromisoformat(prev["end"])).days
        # 只有紧邻的上一个单季才算环比；跨了 2 个季度说明中间缺一期
        row["qoq_revenue"] = (round((row["revenue"] - prev["val"]) / abs(prev["val"]) * 100, 2)
                              if prev["val"] and gap <= 130 else None)
    return rows


def get_financials(ticker: str, use_cache: bool = True) -> dict:
    """
    取一家公司的营收 / 净利润 / 毛利 / 营业利润 / 研发。

    返回 `{ok, ticker, annual:[…], quarterly:[…], missing, cross_check, note}`。
    每个期间一行，含利润率与同比（季度还有环比）。无法判断的比率一律是 None，
    **不用 0 或「—」冒充数字** —— 「没这个数」和「这个数是 0」是两回事。
    """
    ticker = (ticker or "").upper().strip()
    if not ticker:
        return {"ok": False, "error": "缺少 ticker"}

    path = CACHE_DIR / f"{ticker}.json"
    if use_cache:
        with _MEM_LOCK:
            hit = _MEM.get(ticker)
        if hit and time.time() - hit[0] < _TTL:
            out = dict(hit[1])
            out["cached"] = True
            out["cache_age"] = round(time.time() - hit[0], 1)
            return out
        if path.exists() and time.time() - path.stat().st_mtime < _TTL:
            try:
                out = json.loads(path.read_text(encoding="utf-8"))
                out["cached"] = True
                out["cache_age"] = round(time.time() - path.stat().st_mtime, 1)
                with _MEM_LOCK:
                    _MEM[ticker] = (path.stat().st_mtime, out)
                return out
            except (OSError, ValueError):
                pass

    out = _build(ticker)
    out["cached"] = False
    out.setdefault("as_of", time.time())
    if out.get("ok"):
        try:
            path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    with _MEM_LOCK:
        _MEM[ticker] = (time.time(), out)
    return out


def drop_cache(ticker: str | None = None) -> None:
    with _MEM_LOCK:
        if ticker:
            _MEM.pop(ticker.upper(), None)
        else:
            _MEM.clear()


# ---------------------------------------------------------------------
# 给人看的格式化（工具层与页面共用，避免两处各写一份）
# ---------------------------------------------------------------------

def fmt_money(v: float | None) -> str:
    """美元金额 → 中文可读（亿 / 万亿）。None 一律返回「—」，不返回 0。"""
    if v is None:
        return "—"
    a = abs(v)
    if a >= 1e12:
        return f"{v / 1e12:.2f} 万亿"
    if a >= 1e8:
        return f"{v / 1e8:.2f} 亿"
    if a >= 1e4:
        return f"{v / 1e4:.2f} 万"
    return f"{v:,.0f}"


def fmt_pct(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:+.2f}%"
