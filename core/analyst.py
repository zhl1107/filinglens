# -*- coding: utf-8 -*-
"""
华尔街（第三方）对这只票的看法：评级分布、目标价区间、未来 EPS 一致预期。

这个模块的第一条设计原则
--------------------
**它取回来的每一个数字都是别人的观点，不是本工具的结论。**

这不是免责话术，是模块划分的依据 —— 所以它单独一个文件、返回值里带
`third_party: True`、每块数据都强制带来源与家数。把它和 `core/xbrl.py`
（公司自己的原始申报）混在一起，很容易在拼装答案时忘了哪一段是事实、
哪一段是别人的看法，而这两者的分量完全不同：

    「FY2026 营收 2159 亿，同比 +65%」        ← 公司申报，可核对
    「33 位分析师给买入，平均目标价 324」      ← 第三方的观点，会变，可能集体错

把后者当结论用，就是替用户做投资决定；把它当**材料**列出来（标明谁说的、
几个人说的、什么时候的），那是用户做判断时需要的东西。

三个数据质量坑，必须如实处理而不是抹平
------------------------------------
1. **`consensusOverview` 没有日期字段。** 目标价与评级分布是「某一次汇总」的
   结果，但接口不告诉你那次汇总是什么时候 —— 一个不知道何时更新的目标价，
   参考价值完全不同。处理方式：拿 `historicalConsensus` 里最新一条的日期
   作为**时间锚**，并明确说「源站未给该汇总的更新时刻，此处以历史序列最新一期为准」。
2. **两个端点的家数对不上。** 实测 NVDA：`targetprice` 说
   buy 33 / hold 0 / sell 0（合计 33），而 `ratings` 说
   "Based on 39 analysts"。**33 ≠ 39**。谁对不知道 —— 但把两个数字都摆出来、
   标出不一致，比挑一个信要诚实得多（挑错了用户永远不会知道）。
3. **`hold` 为 0 大概率是汇总口径问题。** 同一天的 `historicalConsensus` 里
   是 buy 35 / hold 2 / sell 1。一个 39 位分析师覆盖的大票不可能 0 家持中性。
   所以分布那一栏必须**原样呈现 + 附上历史序列作参照**，不能只给一个整数。

单位与阈值
----------
目标价、现价都是美元；EPS 是每股美元。所有比率均由本模块自己算，
源站只给原始数字，避免「二手算好了但不知道口径」。
"""

from __future__ import annotations

import threading
import time

from core import http, quotes

# 分析师汇总一天变不了几次，缓存给 6 小时
_TTL = 6 * 3600

_UA_JSON = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.nasdaq.com",
}

_MEM_LOCK = threading.Lock()
_MEM: dict[str, tuple[float, dict]] = {}


def _headers(ticker: str) -> dict:
    return {**_UA_JSON,
            "Referer": f"https://www.nasdaq.com/market-activity/stocks/{ticker.lower()}"}


def _f(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _int(v) -> int | None:
    """家数这种字段源站会返回 33.0 —— 转成整数，别让「33.0 家」出现在页面上。"""
    f = _f(v)
    return int(f) if f is not None else None


def _target_price(d: dict) -> dict:
    """目标价区间 + 评级分布（源站的 `consensusOverview`）。"""
    ov = ((d.get("data") or {}).get("consensusOverview")) or {}
    hist = ((d.get("data") or {}).get("historicalConsensus")) or []

    # 时间锚：historicalConsensus 是月度序列，取 x（epoch）最大的那一条
    anchor_date, anchor_val = "", None
    if hist:
        latest = max(hist, key=lambda r: (r.get("x") or 0))
        z = latest.get("z") or {}
        anchor_date = str(z.get("date") or "")
        anchor_val = _f(latest.get("y"))

    buy, hold, sell = (_f(ov.get("buy")), _f(ov.get("hold")), _f(ov.get("sell")))
    counts = [x for x in (buy, hold, sell) if x is not None]
    return {
        "low": _f(ov.get("lowPriceTarget")),
        "mean": _f(ov.get("priceTarget")),
        "high": _f(ov.get("highPriceTarget")),
        "buy": _int(buy), "hold": _int(hold), "sell": _int(sell),
        "count_sum": _int(sum(counts)) if counts else None,
        "as_of": anchor_date,
        "as_of_note": ("源站未给该汇总的更新时刻；此处以月度共识序列的最新一期"
                       f"（{anchor_date}）作为时间锚。"),
        "anchor_value": anchor_val,
        "value_note": ("历史序列里那个数值字段源站没有说明含义：多数月份看着像当期股价，"
                       "但最新一期实测等于均值目标价（324.2）。含义不确定，"
                       "所以**不把它标成股价**，只原样列出供对照。"),
        "history": [{
            "date": str((r.get("z") or {}).get("date") or ""),
            "buy": (r.get("z") or {}).get("buy"),
            "hold": (r.get("z") or {}).get("hold"),
            "sell": (r.get("z") or {}).get("sell"),
            "consensus": (r.get("z") or {}).get("consensus"),
            "value": _f(r.get("y")),
        } for r in sorted(hist, key=lambda x: (x.get("x") or 0))][-6:],
    }


def _ratings(d: dict) -> dict:
    """另一个端点的评级：均值文案 + 家数 + 券商名单（互相验算用）。"""
    data = d.get("data") or {}
    summary = str(data.get("ratingsSummary") or "")
    n = None
    digits = "".join(ch if ch.isdigit() else " " for ch in summary).split()
    if digits:
        n = int(digits[0])
    brokers = [str(b) for b in (data.get("brokerNames") or []) if b]
    moves = data.get("upgradesDowngrades") or []
    return {
        "mean": str(data.get("meanRatingType") or ""),
        "summary": summary,
        "count": n,
        "brokers": brokers,
        "broker_count": len(brokers),
        "upgrades_downgrades": [{
            "date": m.get("date"),
            "firm": m.get("firm"),
            "action": m.get("action"),
            "from": m.get("fromGrade"),
            "to": m.get("toGrade"),
        } for m in moves[:8]],
    }


def _eps_forecast(d: dict) -> dict:
    """未来 EPS 的一致预期（含高低值与最近 4 周的上下修家数）。"""
    data = d.get("data") or {}

    def rows(key: str, take: int) -> list[dict]:
        block = data.get(key) or {}
        out = []
        for r in (block.get("rows") or [])[:take]:
            out.append({
                "period": r.get("fiscalEnd") or "",
                "consensus_eps": _f(r.get("consensusEPSForecast")),
                "high": _f(r.get("highEPSForecast")),
                "low": _f(r.get("lowEPSForecast")),
                "analysts": r.get("noOfEstimates"),
                "revised_up": r.get("up"),
                "revised_down": r.get("down"),
            })
        return out

    return {"quarterly": rows("quarterlyForecast", 4),
            "yearly": rows("yearlyForecast", 3)}


def _consistency(tp: dict, rt: dict) -> dict:
    """
    把「两个端点自己就对不上」这件事算出来并说出来。

    这是本模块最该有的一个字段：不一致本身是**信息**（说明源站汇总口径有差异，
    或者某个端点的数据滞后），抹平它等于替用户做了一个我们并不知道对错的取舍。
    """
    a, b = tp.get("count_sum"), rt.get("count")
    if a is None or b is None:
        return {"consistent": None, "note": "其中一个端点没给家数，无法比对"}
    if a == b:
        return {"consistent": True,
                "note": f"两个端点的分析师家数一致（{a} 位）"}
    return {
        "consistent": False,
        "targetprice_sum": a,
        "ratings_count": b,
        "note": (f"**两个端点的家数对不上**：评级分布合计 {a} 家，"
                 f"评级摘要说 {b} 位分析师（差 {abs(a - b)}）。"
                 f"哪个准无法判断 —— 所以两个数都列出来，请自行核对。"),
    }


def _build(ticker: str) -> dict:
    base = f"https://api.nasdaq.com/api/analyst/{ticker}"
    tp_raw = http.safe_json(f"{base}/targetprice", headers=_headers(ticker),
                            timeout=20, overseas=True, retries=1)
    rt_raw = http.safe_json(f"{base}/ratings", headers=_headers(ticker),
                            timeout=20, overseas=True, retries=1)
    eps_raw = http.safe_json(f"{base}/earnings-forecast", headers=_headers(ticker),
                             timeout=20, overseas=True, retries=1)

    out: dict = {
        "ok": False,
        "ticker": ticker,
        # 这个字段是给上层拼答案时用的开关：它一出现，那段话就必须标明是别人的观点
        "third_party": True,
        "kind": "第三方观点",
        "source": "Nasdaq 分析师汇总（第三方，非本工具结论）",
        "as_of": time.time(),
    }

    got = {}
    if isinstance(tp_raw, dict):
        got["target_price"] = _target_price(tp_raw)
    if isinstance(rt_raw, dict):
        got["ratings"] = _ratings(rt_raw)
    if isinstance(eps_raw, dict):
        got["eps_forecast"] = _eps_forecast(eps_raw)

    if not got:
        out["error"] = "Nasdaq 分析师数据取不到（网络或代理问题）"
        return out

    out.update(got)
    if "target_price" in got and "ratings" in got:
        out["consistency"] = _consistency(got["target_price"], got["ratings"])

    missing = [k for k in ("target_price", "ratings", "eps_forecast") if k not in got]
    if missing:
        out["missing"] = missing

    out["ok"] = True
    out["note"] = (
        "以上全部是**第三方**（券商分析师）的观点，由 Nasdaq 汇总，不是本工具的判断。"
        "第三方观点会变、也可能集体看错；且是汇总值，看不到单家机构的原始报告。"
        "请把它当作「市场上别人怎么看」的一项材料，而不是结论。"
    )
    return out


def get_analyst_view(ticker: str, use_cache: bool = True) -> dict:
    """取第三方评级 / 目标价 / EPS 预期。三个端点，任一失败不影响其他两块。"""
    ticker = (ticker or "").upper().strip()
    if not ticker:
        return {"ok": False, "error": "缺少 ticker"}

    if use_cache:
        with _MEM_LOCK:
            hit = _MEM.get(ticker)
        if hit and time.time() - hit[0] < _TTL:
            out = dict(hit[1])
            out["cached"] = True
            out["cache_age"] = round(time.time() - hit[0], 1)
            return out

    out = _build(ticker)
    out["cached"] = False
    with _MEM_LOCK:
        _MEM[ticker] = (time.time(), out)
    return out


def drop_cache(ticker: str | None = None) -> None:
    with _MEM_LOCK:
        if ticker:
            _MEM.pop(ticker.upper(), None)
        else:
            _MEM.clear()


# =====================================================================
# 估值补充 —— 行情面板缺的那几格
#
# 为什么放在这个文件：Nasdaq 的取数封装（headers / 走代理 / 缓存）都在这儿，
# 为了这几个字段再开一个模块不划算。但要说清楚它们**不是**分析师观点：
# 股息率、年化分红、板块行业、市净率都是**公司事实**，不带 `third_party` 标记。
#
# 三个源各管一段，谁也不是万能：
#   新浪  —— 市值 / 市盈率 / 成交额 / 52 周，但**没有**股息率、市净率
#   腾讯  —— 有股息率、市净率、换手率（本地接口，几十毫秒），但没有板块分类
#   Nasdaq —— 有板块 / 行业 / 除息日 / 3 个月均量，但**只对部分个股**给股息率
#             （KO、XOM 这种老牌高息股的 summary 里根本没有 Yield 这个键）
#
# 所以「股息率」取 Nasdaq 优先、腾讯兜底。优先 Nasdaq 的理由是它自洽：
# 它的 Yield 和它自己的 AnnualizedDividend / 价格算得通；腾讯那一格偶尔
# 会在拆股后滞后（NVDA 实测腾讯 0.24% vs Nasdaq 0.46%）。
#
# 这些字段**不塞进 `/api/quote`**：那是逐秒刷新的快路径，而 Nasdaq 要 2~5 秒。
# 单独一个接口让前端旁路加载，价格跳动不会被它拖住。
# =====================================================================

_PROFILE_TTL = 6 * 3600
_PROFILE_LOCK = threading.Lock()
_PROFILE: dict[str, tuple[float, dict]] = {}

# ---------------------------------------------------------------------
# 板块 / 行业的中文对照
#
# Nasdaq 给的是英文（`Technology` / `Semiconductors`），同花顺、东财那一栏
# 写的是「科技」「半导体」。中文界面上摆一列英文分类，等于让用户自己翻译。
#
# 做法分两层：
#   1. **整串精确匹配**（_IND_ZH）：覆盖面最大的那些先固化，译文可校对；
#   2. **逐词匹配**（_WORD_ZH）：没命中就按词翻，全词都认识才用，
#      有一个词不认识就整体保留英文 —— 半中半英的「饮料（Production/
#      Distribution）」比纯英文更难读。
# 宁可显示英文，也不要瞎猜一个错的中文分类。
# ---------------------------------------------------------------------

_SECTOR_ZH = {
    "technology": "科技",
    "consumer discretionary": "可选消费",
    "consumer staples": "必需消费",
    "health care": "医疗保健",
    "healthcare": "医疗保健",
    "finance": "金融",
    "financials": "金融",
    "industrials": "工业",
    "energy": "能源",
    "materials": "原材料",
    "basic materials": "原材料",
    "real estate": "房地产",
    "telecommunications": "电信",
    "utilities": "公用事业",
    "conglomerates": "综合企业",
}

_IND_ZH = {
    "semiconductors": "半导体",
    "computer manufacturing": "电脑硬件制造",
    "computer software: prepackaged software": "计算机软件：套装软件",
    "computer software: programming, data processing": "计算机软件：编程与数据处理",
    "electronic components": "电子元器件",
    "catalog/specialty distribution": "目录与专业分销",
    "auto manufacturing": "汽车制造",
    "beverages (production/distribution)": "饮料（生产与分销）",
    "integrated oil companies": "综合石油公司",
    "medicinal chemicals and botanical products": "医药化工与植物制品",
    "major banks": "大型银行",
    "biotechnology: pharmaceutical preparations": "生物科技与制药",
    "biotechnology: biological products (no diagnostic substances)": "生物制品",
    "department/specialty retail stores": "百货与专业零售",
    "edp services": "数据处理服务",
    "medical/nursing services": "医疗与护理服务",
    "medical specialities": "医疗器械与专科",
    "property-casualty insurers": "财产与意外险",
    "investment bankers/brokers/service": "投行与经纪服务",
    "finance: consumer services": "消费金融",
    "telecommunications equipment": "通信设备",
    "electric utilities: central": "电力公用事业",
    "real estate investment trusts": "房地产信托",
    "aerospace": "航空航天",
    "steel/iron ore": "钢铁",
    "precious metals": "贵金属",
    "oil & gas production": "油气开采",
    "oil refining/marketing": "炼油与销售",
    "natural gas distribution": "天然气分销",
    "trucking freight/courier services": "货运与快递",
    "restaurants": "餐饮",
    "hotels/resorts": "酒店与度假",
    "apparel": "服装",
    "package goods/cosmetics": "包装消费品与化妆品",
    "food chains": "食品连锁",
    "advertising": "广告",
    "broadcasting": "广播电视",
    "movies/entertainment": "影视娱乐",
    "publishing": "出版",
    "retail: building materials": "建材零售",
    "biotechnology: electromedical & electrotherapeutic products": "生物医用电子",
    "military/government/technical": "军工与政府技术",
    "farming/seeds/milling": "农业与种业",
    "cable & other pay television services": "有线与付费电视",
}

_WORD_ZH = {
    "computer": "电脑", "software": "软件", "services": "服务", "service": "服务",
    "manufacturing": "制造", "equipment": "设备", "products": "产品",
    "production": "生产", "distribution": "分销", "retail": "零售",
    "stores": "商店", "banks": "银行", "major": "大型", "oil": "石油",
    "gas": "天然气", "electric": "电力", "utilities": "公用事业",
    "telecommunications": "通信", "medical": "医疗", "health": "健康",
    "financial": "金融", "insurance": "保险", "investments": "投资",
    "real": "房地产", "estate": "房地产", "trusts": "信托",
}


def _zh_sector(s: str | None) -> str | None:
    if not s:
        return None
    return _SECTOR_ZH.get(str(s).strip().lower())


def _zh_industry(s: str | None) -> str | None:
    if not s:
        return None
    raw = str(s).strip()
    low = " ".join(raw.lower().split())
    if low in ("n/a", ""):
        return None
    hit = _IND_ZH.get(low)
    if hit:
        return hit
    # 逐词兜底：只翻认识的词，遇到不认识的整串保留英文
    words = [w for w in low.replace("/", " / ").replace("&", " & ").split() if w not in ("(", ")", "/", "&", ",")]
    out, unknown = [], False
    for w in words:
        z = _WORD_ZH.get(w)
        if z:
            out.append(z)
        else:
            unknown = True
            break
    return "".join(out) if out and not unknown else None


def get_valuation_profile(ticker: str, use_cache: bool = True) -> dict:
    """
    股息率 / 年化分红 / 市净率 / 换手率 / 板块 / 行业 / 3 个月均量。

    取不到就说取不到（键直接不出现），**不返回 0** ——
    「股息率 0%」和「不知道股息率」是两件完全不同的事，前者会让一只
    高股息股看起来像不分红。

    两个源任一成功就算 `ok=True`：Nasdaq 挂了但腾讯通，照样把股息率和
    市净率给出去，只是没有板块 —— 这比整块 502 有用。
    """
    ticker = (ticker or "").upper().strip()
    if not ticker:
        return {"ok": False, "error": "缺少 ticker"}

    if use_cache:
        with _PROFILE_LOCK:
            hit = _PROFILE.get(ticker)
        if hit and time.time() - hit[0] < _PROFILE_TTL:
            out = dict(hit[1])
            out["cached"] = True
            out["cache_age"] = round(time.time() - hit[0], 1)
            return out

    out: dict = {"ticker": ticker, "sources": [], "as_of": time.time()}
    notes = []

    # ---- 一、Nasdaq：板块 / 行业 / 除息日 / 股息率（部分个股才有） ----
    try:
        raw = http.safe_json(
            f"https://api.nasdaq.com/api/quote/{ticker}/summary",
            params={"assetclass": "stocks"},
            headers=_headers(ticker), timeout=20, overseas=True, retries=1,
        )
    except Exception as exc:                                 # noqa: BLE001
        raw = None
        notes.append(f"Nasdaq 概况取不到（{type(exc).__name__}）")

    sb = (((raw or {}).get("data") or {}).get("summaryData")) or {}

    def val(key):
        return (sb.get(key) or {}).get("value")

    def pct(s):
        try:
            return float(str(s).replace("%", "").replace("$", "").replace(",", ""))
        except (TypeError, ValueError):
            return None

    if sb:
        out["sources"].append("Nasdaq company summary")
        for key, name in (("Sector", "sector"), ("Industry", "industry"),
                          ("ExDividendDate", "ex_dividend_date"),
                          ("DividendPaymentDate", "dividend_pay_date")):
            if val(key) and str(val(key)).strip() not in ("N/A", ""):
                out[name] = str(val(key)).strip()
        # 同一份分类再给一份中文：页面直接显示中文，原文留着便于核对
        if out.get("sector"):
            z = _zh_sector(out["sector"])
            if z:
                out["sector_zh"] = z
        if out.get("industry"):
            z = _zh_industry(out["industry"])
            if z:
                out["industry_zh"] = z
        for key, name in (("Yield", "dividend_yield"),
                          ("AnnualizedDividend", "annual_dividend")):
            v = pct(val(key))
            if v is not None:
                out[name] = v
        for key, name in (("AverageVolume", "avg_volume_3m"),
                          ("MarketCap", "market_cap")):
            v = _f(str(val(key) or "").replace(",", ""))
            if v is not None:
                out[name] = v
    elif not notes:
        notes.append("Nasdaq 公司概况里没有可用字段")

    # ---- 二、腾讯：股息率兜底 + 市净率 + 换手率 ----
    # 走的是本地接口（qt.gtimg.cn），几十毫秒，和 Nasdaq 的 2~5 秒不是一个量级
    try:
        tq, _ = quotes.fetch_tencent_batch([ticker])
        t = tq.get(ticker) or {}
    except Exception:                                        # noqa: BLE001
        t = {}

    if t:
        out["sources"].append("腾讯行情")
        if "dividend_yield" not in out and t.get("dividend_yield"):
            out["dividend_yield"] = t["dividend_yield"]
            out["dividend_yield_source"] = "tencent"
        elif t.get("dividend_yield"):
            out["dividend_yield_source"] = "nasdaq"
        if t.get("pb"):
            out["pb"] = t["pb"]
        if t.get("turnover_rate") is not None:
            out["turnover_rate"] = t["turnover_rate"]
        if t.get("shares"):
            out["shares"] = t["shares"]

    ok = bool(sb or t)
    out["ok"] = ok
    out["cached"] = False
    if not ok:
        out["error"] = "；".join(notes) or "两个源都没有返回可解析的数据"
        return out
    if notes:
        out["note"] = "；".join(notes)
    # 只留下真的取到的键；`None` 一律不出现，前端就不会画出一格空数字
    out = {k: v for k, v in out.items() if v is not None}

    with _PROFILE_LOCK:
        _PROFILE[ticker] = (time.time(), out)
    return out


# 老名字保留一个别名：早先只有股息，现在扩到估值了，但外部可能还在按旧名调
get_dividend_profile = get_valuation_profile


def fmt_target_range(tp: dict, last: float | None = None) -> str:
    """
    把目标价区间写成人话，并**顺带给出它与现价的距离**。

    为什么要算这个距离：不给出距离，「平均目标价 324」需要用户自己去和现价比；
    给出距离，用户还是得自己下结论，但至少不用做除法。
    这个模块只负责把材料摆平，不负责说「所以还有 49% 空间就是看涨」。
    """
    lo, mean, hi = tp.get("low"), tp.get("mean"), tp.get("high")
    if mean is None and lo is None and hi is None:
        return "暂无（源站没给目标价）"
    seg = f"${lo:,.2f} ~ ${hi:,.2f}" if (lo is not None and hi is not None) else "区间不全"
    s = f"{seg}，均值 ${mean:,.2f}" if mean is not None else seg
    if last and mean:
        s += f"（均值比现价 ${last:,.2f} 高 {(mean - last) / last * 100:+.1f}%）"
    return s
