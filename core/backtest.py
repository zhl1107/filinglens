# -*- coding: utf-8 -*-
"""
历史回报回测：一次性买入 / 定期定投，单标的展示 + 双标的对比。

口径（写死在代码里，页面上也要照这个说法写）
--------------------------------------------
1. **只算股价涨幅，不计分红再投资。** 分红在免费源上拿不干净
   （2026-10-20 实测：Nasdaq 六个分红端点全 404、Stooq 有 JS 反爬、
   yfinance 本机不可用），所以本工具明确**不含分红**，
   并在返回里写死 `include_dividends: False` 让页面如实标注。
   对高股息标的和长期持有，这会**系统性低估**真实回报 —— 这句话必须显示出来。
2. **复权只用数据源自带的前复权，关闭断崖推断。**
   `quotes.detect_splits()` 靠「相邻两天价格比接近 2/3/4/10」推断拆股，
   实测会**把分红除息误判成拆股**（KO 1991-05-10 真实比例 2.04、
   1994-05-10 为 2.01，都因除息偏离而落在 8% 容差外或内，结果不可控），
   也会漏掉除息后被拉离整数的那些。既然数据源已经给了前复权价
   （新浪 A 股 / 东财美股），就不该再叠一层推断 —— 那是**二次复权**，
   会把历史价格除成负数（AAPL 2005 年附近实测出现 -8.98）。
3. **不含分红、但含拆股的净值比例**，对同一起止区间的两只标的完全可比。
4. 定投按**每月首个交易日收盘价**买入；一次性买入按**起始日收盘价**。
   用收盘价而不是次日开盘价，是为了让结果可复现（不依赖「哪天算起」的歧义）。

为什么不用「每个交易日」做定投
------------------------------
每月一次足够回答「坚持定投到底赚多少」，而交易日会有 20~30 倍的采样点，
曲线难读、计算也慢。真实定投也是按月发工资后买入，月频更贴近实际。
"""

from __future__ import annotations

import math
from datetime import date

import pandas as pd

DISCLAIMER = (
    "本结果只算股价涨幅，未计入分红再投资，也不代表未来收益。"
    "历史数据来自第三方公开接口，可能存在缺失或错漏。不构成投资建议。"
)


# ---------- 取数 ----------


def _usd_cny() -> dict:
    """人民币视角用的汇率：只取现价，取不到就如实说取不到。"""
    from core import http

    try:
        r = http.get("https://hq.sinajs.cn/list=fx_susdcny",
                     headers={"Referer": "https://finance.sina.com.cn/"}, timeout=15, retries=0)
        r.encoding = "gbk"
        body = r.text.split('"')[1] if '"' in r.text else ""
        parts = body.split(",")
        rate = float(parts[1])
        if rate > 0:
            return {"usd_cny": rate, "at": parts[0], "ok": True}
    except Exception as exc:                                  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:120]}
    return {"ok": False, "error": "汇率格式无法解析"}


def normalize_code(code: str) -> tuple[str, str]:
    """
    把用户输入收口成 (内部代码, 市场)。

    A 股：`600519` / `sh600519` / `SZ000001` / `000001.SZ` 都要能认。
    美股：`NVDA` / `BRK.B` 原样。
    """
    c = (code or "").strip()
    if not c:
        return "", ""
    low = c.lower()
    if low.startswith(("sh", "sz", "bj")) and low[2:].isdigit() and len(low) == 8:
        return low, "cn"
    if "." in c and c.split(".")[-1].upper() in ("SH", "SZ", "BJ") and c.split(".")[0].isdigit():
        num, ex = c.split(".")[0], c.split(".")[-1].lower()
        return f"{ex}{num}", "cn"
    if c.isdigit() and len(c) == 6:
        # 交易所归属不能只看首位数字：指数最容易错 ——
        # 沪深 300 是 `sh000300`，而 `000300` 首位是 0，按「0 开头 = 深市」会变成 `sz000300`，
        # 那是个**不存在的代码**，取数返回空，用户只看到「没取到行情」。
        # 已知指数用白名单直接定，其余按个股规则（6/9 沪、0/3 深、4/8 北）。
        idx = _CN_INDEX_PREFIX.get(c)
        if idx:
            return f"{idx}{c}", "cn"
        if c in _CN_AMBIGUOUS:
            # 不猜：猜错会把上证综指当成平安银行，两个数字天差地别。
            return "", "ambiguous"
        ex = "sh" if c[0] in "69" else ("bj" if c[0] in "48" else "sz")
        return f"{ex}{c}", "cn"
    return c.upper(), "us"


# 指数代码 → 交易所。只收**确认过**的，避免把个股误当指数。
# 注意 `000001` 有歧义：既是上证综指，也是深市平安银行。
# 所以不带前缀时**不猜**，交给调用方提示用户写 `sh000001` 或 `sz000001`。
_CN_INDEX_PREFIX = {
    "000300": "sh", "000016": "sh", "000905": "sh",
    "000852": "sh", "000688": "sh", "000010": "sh",
    "399001": "sz", "399006": "sz", "399005": "sz",
}
_CN_AMBIGUOUS = {"000001"}


def _load_us_series(ticker: str) -> tuple:
    """
    美股取数：**每个标的自选最合适的一路**，而不是全局只认一个源。

    为什么不能一刀切（2026-10-20 两轮实测的教训）
    --------------------------------------------
    两个源各有各的毛病，且**毛病和标的相关**：

    | 源 | 优点 | 问题 | 实测受影响标的 |
    |---|---|---|---|
    | 东财 `fqt=1` | 真正的前复权；QQQ 有 6483 根覆盖 2001 年至今、零负价 | 拆股多的标的早期被除成**负数**或极小数（AAPL 2010 年给 0.093，NVDA 4115 个非正价） | AAPL / NVDA |
    | 新浪原始价 | 真实成交价，永不出现负数 | **未复权**；且有长期空洞（QQQ 缺 2004-12-31~2011-04-26 共 2307 天） | QQQ / AAPL / NVDA |

    照其中任何一个走都会出错：全局用东财 → AAPL 算出 36 万 %；
    全局用新浪 → QQQ 从 2005 年定投直接报「数据缺失」，而东财明明有完整数据。

    所以这里按标的择优，判据是**可用性**而不是「哪个更好」：
      1. 取两份数据，各自剔除非正价后，看**非正价占比**是否超过 2%；
      2. 再看**最早可用日期**谁更早（更早 = 覆盖更长，能算更长的区间）；
      3. 优先选「干净的、覆盖更长的」；东财干净且更长就用东财，否则用新浪。
    被放弃的那条路径的原因会写进返回的 `note`，不让用户以为「工具就是查不到」。
    """
    from core import corp_actions, quotes

    # ---- 候选一：东财前复权 ----
    em_df = quotes.get_us_qfq_history(ticker, period="max")
    em_ok, em_why, em_start = False, "无数据", None
    if em_df is not None and not em_df.empty:
        neg = int((em_df["close"] <= 0).sum())
        ratio = neg / len(em_df) if len(em_df) else 1.0
        if ratio > 0.02:
            em_why = f"前复权早期有 {ratio*100:.0f}% 非正价（数据缺陷）"
        else:
            clean = em_df[em_df["close"] > 0]
            if not clean.empty:
                em_ok, em_start = True, str(clean["date"].iloc[0])
                em_df = clean.reset_index(drop=True)

    # ---- 候选二：新浪原始价 + 已知拆股表 ----
    raw = quotes.get_price_history(ticker, period="max", adjust=False)
    events = corp_actions.known_splits(ticker, "us")
    sn_df, sn_ok, sn_start = None, False, None
    if raw is not None and not raw.empty:
        if events:
            sn_df = quotes.apply_split_adjustment(
                raw.copy(), [{"date": d, "ratio": r} for d, r in sorted(events.items())])
            sn_src = f"新浪美股原始价 + 已知拆股表复权（{len(events)} 次）"
        else:
            sn_df = raw
            sn_src = "新浪美股（未复权，仅供参考）"
        clean = sn_df[sn_df["close"] > 0]
        if not clean.empty:
            sn_df, sn_ok, sn_start = clean.reset_index(drop=True), True, str(clean["date"].iloc[0])

    # ---- 择优 ----
    if em_ok and sn_ok:
        # 两边都干净：选覆盖更早的那份。日期字符串可直接比大小（ISO 格式）。
        if em_start <= sn_start:
            return em_df, f"东方财富美股（前复权，源自带；覆盖自 {em_start}）"
        # 东财更新但起点晚得多（早期段有缺陷被剔除），新浪+拆股表覆盖更长时选新浪
        return sn_df, sn_src
    if em_ok:
        return em_df, f"东方财富美股（前复权，源自带；覆盖自 {em_start}）"
    if sn_ok:
        return sn_df, (sn_src + f"（东财源不可用：{em_why}）" if em_df is None or em_df.empty
                       else sn_src + f"（东财源数据缺陷：{em_why}）")
    return pd.DataFrame(), "无可用数据源"


def load_series(code: str) -> dict:
    """
    取一段尽量长的前复权日线，并如实报告来源、覆盖范围、有无异常值。

    返回 {ok, ticker, market, name, rows[[date, close]], source, start, end,
          warnings[], error}

    `code` 允许直接是**中文名**（「工商银行」「茅台」）：这时先解析成代码再取数。
    前端本该在提交前就解析好，但**后端不能依赖前端做对** —— 实测出现过
    输入框里留着中文名直接提交的情况，那时只会回「没取到这个代码的历史行情」，
    而这个提示完全指不到「你其实没选中」这个真实原因。后端兜一层，
    用户至少能拿到结果，且 `resolved_from` 会如实说明「这是根据名字解析的」。
    """
    from core import quotes, symbols_catalog

    raw_code = (code or "").strip()
    resolved_from = None
    ticker, market = normalize_code(raw_code)

    # 既不是代码形状、也不像指数 → 试着当名字解析
    looks_like_code = bool(ticker) and (
        (ticker.isascii() and not ticker.isdigit()) or
        (ticker.isdigit() and len(ticker) == 6) or
        (ticker[:2].lower() in ("sh", "sz", "bj"))
    )
    if raw_code and not looks_like_code:
        hit = None
        try:
            local = symbols_catalog.search(raw_code, limit=1)
            if local and (local[0]["name"] == raw_code or raw_code in local[0]["name"]):
                hit = local[0]
        except Exception:
            hit = None
        if hit is None:
            # 本地清单覆盖有限（纳指100 + 常见 A 股），再问一次联网搜索
            try:
                rows = quotes.search_stocks(raw_code, limit=5) or []
                for h in rows:
                    nm = h.get("name") or ""
                    if nm == raw_code or raw_code in nm or nm in raw_code:
                        c = h.get("ticker") or ""
                        if c:
                            norm, mkt = normalize_code(c)
                            if mkt != "ambiguous":
                                hit = {"code": norm, "name": nm}
                                break
            except Exception:
                hit = None
        if hit:
            resolved_from = raw_code
            ticker, market = normalize_code(hit["code"])

    # 取中文名/英文名，给页面显示「工商银行（601398）」这样的标题。
    # 只有代码的话，用户对着图表看半天也不知道 sh601398 是哪家公司。
    display_name = ""
    try:
        for row in symbols_catalog.catalog():
            if row["code"].lower() == ticker.lower():
                display_name = row["name"]
                break
        if not display_name:
            web = quotes.search_stocks(ticker, limit=5) or []
            for h in web:
                if (h.get("ticker") or "").lower() == ticker.lower().replace("sh", "").replace("sz", ""):
                    display_name = h.get("name") or ""
                    break
            if not display_name and web:
                display_name = web[0].get("name") or ""
    except Exception:
        display_name = ""

    if market == "ambiguous":
        return {"ok": False,
                "error": (f"{raw_code} 有歧义：既是上证综指（sh{raw_code}）"
                          f"也是深市个股（sz{raw_code}）。请写明交易所前缀。")}
    if not ticker:
        return {"ok": False, "error": "没有给出代码。"}

    if market == "cn":
        df = quotes.get_cn_price_history(ticker, period="max")
        source = "新浪 A 股（前复权，源自带）"
    else:
        df, source = _load_us_series(ticker)

    if df is None or df.empty:
        return {"ok": False, "ticker": ticker, "market": market,
                "error": "没取到这个代码的历史行情。该代码可能未上市、已退市，或数据源不覆盖。"}

    warnings: list[str] = []
    if "未复权" in source:
        warnings.append("该标的只有未复权数据，长区间收益可能因拆股而失真。")
    elif "已知拆股表" in source:
        warnings.append("复权按人工核对的拆股表计算；分红除息未做复权，高股息标的会低估。")

    df = df.dropna(subset=["close"])
    bad = int((df["close"] <= 0).sum())
    if bad:
        # 前复权在极早期会被除成负数（东财 fqt=1 实测），保留它们会算出荒谬的收益。
        warnings.append(f"数据源有 {bad} 个非正价格（前复权早期缺陷），已剔除。")
    df = df[df["close"] > 0]
    if df.empty:
        return {"ok": False, "ticker": ticker, "market": market,
                "error": "取到的行情全是无效价格。"}

    raw_n = len(df)
    df = df.reset_index(drop=True)

    # 长期数据空洞必须查出来并**顶到用户脸上**。
    # 实测 QQQ：新浪的原始日线在 2004-12-31 与 2011-04-26 之间**整整缺 6 年**，
    # 不报的话，用户选了「2005 年至今定投」，实际起点却是 2011 年 ——
    # 结果照常算出来、看着很正常，只是短了一大截。这是最难发现的一类错。
    gaps = []
    ds = df["date"].tolist()
    for i in range(1, len(ds)):
        try:
            a = date.fromisoformat(ds[i - 1])
            b = date.fromisoformat(ds[i])
        except ValueError:
            continue
        span = (b - a).days
        if span > 45:                       # 超过一个半月没有数据 = 可疑空洞
            gaps.append({"from": ds[i - 1], "to": ds[i], "days": span})
    if gaps:
        worst = max(gaps, key=lambda g: g["days"])
        warnings.append(
            f"数据在 {worst['from']} 与 {worst['to']} 之间缺 {worst['days']} 天"
            f"（共 {len(gaps)} 处空洞），该区间的收益无法计算。"
        )

    # 显示用的代码：A 股去掉 sh/sz 前缀。
    # 国内用户认的是「格力电器 000651」，写成 sz000651 反而多一个要忽略的前缀；
    # 美股保持原样（NVDA / BRK.B）。
    show_code = ticker[2:] if market == "cn" and ticker[:2].lower() in ("sh", "sz", "bj") else ticker
    return {
        "ok": True,
        "ticker": ticker,
        "market": market,
        "name": display_name,
        # 标题必须能一眼看出是哪家公司：只给代码，读图的人无从判断
        "label": (f"{display_name}（{show_code}）" if display_name else show_code),
        "resolved_from": resolved_from,   # 非空表示「这是按名字解析出来的代码」
        "dates": df["date"].tolist(),
        "closes": df["close"].astype(float).tolist(),
        "source": source,
        "start": str(df["date"].iloc[0]),
        "end": str(df["date"].iloc[-1]),
        "bars": raw_n,
        "gaps": gaps,
        "warnings": warnings,
    }


# ---------- 计算 ----------


def _idx_on_or_after(dates: list[str], target: str) -> int | None:
    for i, d in enumerate(dates):
        if d >= target:
            return i
    return None


def _idx_on_or_before(dates: list[str], target: str) -> int | None:
    out = None
    for i, d in enumerate(dates):
        if d <= target:
            out = i
        else:
            break
    return out


def _metrics(gained: float, invested: float, days: float) -> dict:
    """收益率 / 年化 / 投入产出比。days 用**自然日**，年化按 365.25 折年。"""
    profit = gained - invested
    ret = (gained / invested - 1) if invested > 0 else None
    years = days / 365.25 if days > 0 else 0
    cagr = None
    if invested > 0 and gained > 0 and years > 0:
        cagr = (gained / invested) ** (1 / years) - 1
    return {
        "invested": round(invested, 2),
        "value": round(gained, 2),
        "profit": round(profit, 2),
        "return_pct": None if ret is None else round(ret * 100, 2),
        "cagr_pct": None if cagr is None else round(cagr * 100, 2),
        "multiple": None if invested <= 0 else round(gained / invested, 4),
        "years": round(years, 2),
    }


def run_one(code: str, amount: float, start: str, end: str,
            mode: str = "lump", *, usd_cny: float | None = None) -> dict:
    """
    单标的回测。

    mode="lump"  一次性买入 amount 元人民币
    mode="dca"   每月（首个交易日）买入 amount 元人民币

    投入、成交价格、累计投入和市值统一以人民币计算。美元行情使用本次查询
    汇率统一折算，未模拟历史汇率波动。

    `start` / `end` 是 `YYYY-MM` 或 `YYYY-MM-DD`。
    """
    mode = "dca" if str(mode).lower() in ("dca", "monthly", "定投") else "lump"
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "投入金额不是数字。"}
    if not math.isfinite(amount) or not (amount > 0):
        return {"ok": False, "error": "投入金额必须大于 0。"}

    s = _norm_v(start, end=False)
    e = _norm_v(end, end=True)
    if not s or not e:
        return {"ok": False, "error": "起止时间格式应为 YYYY-MM 或 YYYY-MM-DD。"}
    if s > e:
        return {"ok": False, "error": "起始时间晚于结束时间。"}

    series = load_series(code)
    if not series.get("ok"):
        return series
    dates, closes = series["dates"], series["closes"]
    ticker, market = series["ticker"], series["market"]
    fx = None
    rate = 1.0
    if market == "us":
        fx = _usd_cny() if usd_cny is None else {"ok": True, "usd_cny": usd_cny}
        try:
            rate = float(fx.get("usd_cny")) if fx.get("ok") else 0.0
        except (TypeError, ValueError):
            rate = 0.0
        if not math.isfinite(rate) or rate <= 0:
            return {"ok": False, "ticker": ticker, "market": market,
                    "error": "美元兑人民币汇率暂不可用，无法按人民币本金测算，请稍后重试。"}

    lo = _idx_on_or_after(dates, s)
    hi = _idx_on_or_before(dates, e)
    if lo is None or hi is None or hi <= lo:
        return {**series, "ok": False,
                "error": (f"该标的在 {s} ~ {e} 区间内没有足够行情"
                          f"（数据覆盖 {series['start']} ~ {series['end']}）。")}

    window = dates[lo:hi + 1]
    # 先把每股价格换成人民币，再用同一笔人民币本金买入，不能把本金当美元。
    px = [p * rate for p in closes[lo:hi + 1]]
    warnings = list(series["warnings"])

    # 起点比实际数据晚，有两种完全不同的原因，必须分开处理：
    #   · 落在**数据空洞**里（源站缺了一段）→ 数据有问题，不能假装正常，直接报错；
    #   · 只是**上市较晚**（很常见：新股、次新股）→ 这不是错误，
    #     按首日开始算，但必须告警，否则「从 26 年 1 月拿到现在」实际是
    #     从 7 月上市算起，用户以为区间更长。
    if dates[lo] > s:
        try:
            skipped = (date.fromisoformat(dates[lo]) - date.fromisoformat(s)).days
        except ValueError:
            skipped = 0
        if skipped > 45:
            for g in series.get("gaps", []):
                if g["from"] < s < g["to"]:
                    # 不静默把起点推到空洞之后：那会让「从 2005 年定投」
                    # 实际变成「从 2011 年定投」，而少掉的几年恰恰收益最关键。
                    # 但要给出**具体能用哪天**，否则用户只知道「不行」。
                    return {**series, "ok": False,
                            "gap": g,
                            "suggest_start": g["to"],
                            "error": (f"数据源在 {g['from']} ~ {g['to']} 之间没有行情"
                                      f"（缺 {g['days']} 天），无法从 {s} 起算。"
                                      f"改成从 {g['to']} 开始，或换一个标的。")}
            # 起点被调整这件事走 `start_adjusted` 字段单独上报，
            # 不再塞进 warnings —— 否则页面会显示两遍同一句话。
            start_adjusted = {"requested": s, "actual": dates[lo]}
        else:
            start_adjusted = None
    else:
        start_adjusted = None



    units = 0.0
    invested = 0.0
    buys: list[dict] = []
    if mode == "lump":
        units = amount / px[0]
        invested = amount
        buys.append({"date": window[0], "price": round(px[0], 4), "amount": amount})
    else:
        seen = set()
        for d, p in zip(window, px):
            k = d[:7]
            if k in seen:
                continue
            seen.add(k)                       # 每月首个交易日的收盘价买入
            qty = amount / p
            units += qty
            invested += amount
            buys.append({"date": d, "price": round(p, 4), "amount": amount})

    value = units * px[-1]
    day_span = (date.fromisoformat(window[-1]) - date.fromisoformat(window[0])).days
    m = _metrics(value, invested, day_span)

    # ★ 最后一道 sanity check：收益率高到不可能是**价格数字错了**的典型症状。
    # 实测过的翻车：东财前复权把 AAPL 2010 年的价格给成 0.093，
    # 算出来「涨 368653%」；NVDA 一个源给了 482322%。
    # 这类数字一旦上屏，用户对整份数据的信任就没了，所以宁可拒绝出结果，
    # 也不让一个明显荒谬的数字过关。阈值取 1,000,000%（一万倍）：
    # 真实个股在这个尺度上极为罕见，而数据错误常常超出一个数量级。
    if m["return_pct"] is not None and abs(m["return_pct"]) > 1_000_000:
        return {
            "ok": False, "ticker": ticker, "market": market, "source": series["source"],
            "error": (f"算出的收益率异常（{m['return_pct']:.0f}%），"
                      f"多半是 {window[0]} 附近的价格数据有误，已拒绝展示。"),
            "warnings": warnings + ["该标的的历史价格疑似异常，结果不可信。"],
        }

    # 净值曲线：以「起始日 = 100」等比例呈现。让两条不同币种、不同价位的线可比。
    base = px[0]
    curve = [round(p / base * 100, 4) for p in px]

    # ★ 账面总额序列：动画播放要的是「这笔钱逐日变成多少万」，
    # 而不是归一化后的指数。两者形状相同、单位不同：
    #   · 曲线看相对强弱，和币种、价位无关；
    #   · 总额看「我到底赚了多少」，是用户真正关心的那个数。
    # 一次性买入时总额 = 份额 × 当日价；定投时总额随每月的买入累加。
    # 这段与下面的 dca_ledger 是同一份数据，合并计算以免两处口径分叉。
    book_value = []
    running_invested = []
    _units = 0.0
    _cash = 0.0
    _bi = iter(buys)
    _nxt = next(_bi, None)
    for d, p in zip(window, px):
        if mode == "lump":
            _units = amount / px[0]
            _cash = amount
        else:
            while _nxt is not None and _nxt["date"] <= d:
                _cash += _nxt["amount"]
                _units += _nxt["amount"] / p
                _nxt = next(_bi, None)
        book_value.append(round(_units * p, 2))
        running_invested.append(round(_cash, 2))

    # 最大回撤：从任一历史高点跌下来的最大幅度，期间以**累计投入**为基准
    # （定投时本金在涨，所以用「市值 / 累计投入」判断是否创新高，而不是看绝对值）。
    peak_ratio = 0.0
    peak_date = window[0]
    mdd = {"pct": 0.0, "from": None, "to": None}
    ratio_series = []
    for d, v, inv in zip(window, book_value, running_invested):
        r = (v / inv) if inv > 0 else 1.0
        ratio_series.append(r)
        if r > peak_ratio or peak_ratio == 0.0:
            peak_ratio = r
            peak_date = d
        dd = (r / peak_ratio - 1) * 100 if peak_ratio else 0.0
        if dd < mdd["pct"]:
            mdd = {"pct": round(dd, 2), "from": peak_date, "to": d}
    extra_mdd = mdd

    # 定投时另给一条「投入本金 vs 市值」的对照，回答「一路投进去到底赚没赚」。
    # 定投的关键不是最终倍数，而是**任何一天市值是否高于已投入本金** ——
    # 中途长期浮亏是很常见的结果，必须让它看得见。
    extra: dict = {}
    if mode == "dca":
        running = [{"date": d, "invested": inv, "value": v}
                   for d, v, inv in zip(window, book_value, running_invested)]
        worst = None                       # 市值 / 本金 的最低点
        for item in running:
            ratio = (item["value"] / item["invested"]) if item["invested"] > 0 else 1.0
            if item["invested"] > 0 and (worst is None or ratio < worst["ratio"]):
                worst = {"date": item["date"], "ratio": round(ratio, 4),
                         "invested": item["invested"], "value": item["value"]}
        extra["dca_ledger"] = running
        extra["worst_drawdown_point"] = worst

    # 所有金额已统一为人民币，不能再次乘汇率。
    cny = None
    if market == "us":
        cny = {"rate": rate,
               "value": m["value"],
               "profit": m["profit"],
               # 说准确：买卖两端用同一汇率，汇率在收益率里被约掉，
               # 所以这个口径**不含**美元升贬值带来的收益。
               # 写成「未模拟历史汇率波动」容易被读成「模拟了汇率、只是简略」。
               "note": ("金额以人民币计；美股按本次汇率折算，买入与估值用同一汇率，"
                        "因此收益率不含汇率波动带来的部分。")}

    return {
        "ok": True,
        "ticker": series["ticker"],
        "market": series["market"],
        "name": series.get("name") or "",
        "label": series.get("label") or series["ticker"],
        "resolved_from": series.get("resolved_from"),
        "mode": mode,
        "amount": amount,
        "currency": "CNY",
        "quote_currency": "USD" if market == "us" else "CNY",
        "exchange_rate": rate,
        "fx": fx,
        "start": window[0],
        "end": window[-1],
        "requested_start": s,
        "start_adjusted": start_adjusted,
        "data_start": series["start"],
        "data_end": series["end"],
        "source": series["source"],
        "include_dividends": False,
        **m,
        "curve": curve,
        "curveDates": window,      # 与 curve 一一对应的日期轴，前端画图要用
        "bookValue": book_value,   # 账面总额（动画主图），与 curveDates 等长
        "investedSeries": running_invested,   # 同期累计投入
        "maxDrawdown": extra_mdd,  # 最大回撤 {pct, from, to}
        "_dates": window,          # 给 compare 对齐横轴用；对外接口会剥离
        "_closes": px,
        "buys": buys[:60],
        "buy_count": len(buys),
        "cny_view": cny,
        "warnings": warnings,
        "disclaimer": DISCLAIMER,
        **extra,
    }


def _norm_v(v: str, *, end: bool) -> str | None:
    """
    把 YYYY-MM / YYYY-MM-DD / YYYY 收口成日期。

    **`YYYY-MM` 作结束时必须落到该月最后一天**，否则「拿到 2026-10」会被
    当成 `2026-10-01`，把整个 10 月截掉 —— 用户看到的「到现在」少了半个月，
    而且不会有任何报错。这是最容易被忽略的一类错：结果看着正常，只是短了一截。
    """
    v = (v or "").strip().replace("/", "-")
    if not v:
        return None
    parts = v.split("-")
    try:
        if len(parts) == 1:
            y = int(parts[0])
            if 1970 <= y <= 2100:
                return f"{y:04d}-12-31" if end else f"{y:04d}-01-01"
            return None
        if len(parts) == 2:
            y, mth = int(parts[0]), int(parts[1])
            if not (1970 <= y <= 2100 and 1 <= mth <= 12):
                return None
            if not end:
                return f"{y:04d}-{mth:02d}-01"
            if mth == 12:
                return f"{y:04d}-12-31"
            nxt = date(y, mth + 1, 1)
            return (nxt - __import__("datetime").timedelta(days=1)).isoformat()
        if len(parts) == 3:
            y, mth, d = int(parts[0]), int(parts[1]), int(parts[2])
            date(y, mth, d)
            return f"{y:04d}-{mth:02d}-{d:02d}"
    except ValueError:
        return None
    return None


def compare(codes: list[str], amount: float, start: str, end: str,
            mode: str = "lump") -> dict:
    """
    2~3 只标的对比。每条曲线都从起始日归一到 100，
    这样「谁涨得多」看曲线高低就能一眼比出来，与币种和价位无关。
    """
    codes = [c for c in (codes or []) if str(c or "").strip()][:3]
    if len(codes) < 2:
        return {"ok": False, "error": "至少选两只标的才能对比。"}

    fx = _usd_cny()

    # 第一步：先探出每只标的的**真实起点**，再在共同区间上重算一次。
    # 不这么做的话，「长鑫 7 月才上市、美光从 1 月算起」会拿两个完全不同的
    # 区间去比 —— 差距里混进了「区间不同」这个与选股无关的因素。
    # 用同一区间比，才是用户想看的「同样投 20 万，同期谁赚得多」。
    #
    # 规则（用户明确要求）：**以较晚上市的那个为准**。
    # 长鑫 7 月才上市，那就连美光也只从 7 月开始算 —— 不是各算各的。
    requested_start = start
    req_norm = _norm_v(start, end=False) or "1900-01-01"
    start_aligned = False
    late_names: list[str] = []          # 谁把起点推后了（要在重算之前记下来）
    early_names: list[str] = []
    align_reason = ""                   # 起点为什么被调整，要如实告诉用户

    def _probe_all(at: str) -> list[dict]:
        return [run_one(c, amount, at, end, mode, usd_cny=fx.get("usd_cny", 0))
                for c in codes]

    probe = _probe_all(start)
    ok_probe = [p for p in probe if p.get("ok")]

    # ① 有的标的在**请求起点**上根本算不出来（数据空洞 / 覆盖不足 / 上市较晚）。
    #
    # 实测（2026-10-20）：NVDA 缺 2004-12-31~2009-09-16、MU 最早 2009-12-30，
    # 用户选「2006-02 至今」→ 两只都算不了 → 只回一句「能取到行情的标的不足两只」。
    # 可它们**其实都能算**，只是起点得挪到 2009-12-30。
    # 按用户定的规则（以较晚的为准），这里算出「双都能用的最早日期」重试一次，
    # 并把「为什么挪了」写清楚 —— 静默改起点会撒谎，直接报错又是白白让人重选。
    if len(ok_probe) < 2:
        cands = [p["start"] for p in probe if p.get("ok")]
        cands += [p["suggest_start"] for p in probe
                  if (not p.get("ok")) and p.get("suggest_start")]
        hard_fail = [p for p in probe
                     if (not p.get("ok")) and not p.get("suggest_start")]
        cand = max(cands) if cands else None
        # 只有「全是起点问题」才值得重试：代码不存在这类硬失败，换日期也没用
        if cand and cand > req_norm and not hard_fail:
            retry = _probe_all(cand)
            if sum(1 for p in retry if p.get("ok")) > len(ok_probe):
                moved = [p["ticker"] for p in probe
                         if (not p.get("ok")) and p.get("suggest_start")]
                align_reason = (
                    f"你选的起点 {req_norm} 在 {'/'.join(moved) or '部分标的'} 上不可用"
                    f"（数据缺失或上市较晚），已按双方都能取到的最早日期 {cand} 起算。")
                probe, ok_probe = retry, [p for p in retry if p.get("ok")]
                start_aligned = True

    if len(ok_probe) >= 2:
        common_start = max(p["start"] for p in ok_probe)
        has_moved = any(p["start"] != ok_probe[0]["start"] for p in ok_probe)
        if has_moved:
            # 对齐之前先拍一张「谁起点在哪」的快照。
            # 重算之后大家都被截到同一天，届时再看就分不出是谁拖后了。
            late_names = [p["ticker"] for p in ok_probe if p["start"] == common_start]
            early_names = [p["ticker"] for p in ok_probe if p["start"] < common_start]
            start_aligned = True
            start = common_start          # 对齐到最晚的那个起点，重算所有标的
            probe = _probe_all(start)
            ok_probe = [p for p in probe if p.get("ok")]
    else:
        common_start = None

    rows = []
    ok_rows = []
    for r in probe:
        rows.append({k: v for k, v in r.items()
                     if k not in ("dates", "closes")})
        if r.get("ok"):
            ok_rows.append(r)

    if len(ok_rows) < 2:
        # 只回一句「不足两只」是最没用的报错：用户根本不知道是哪只不行、为什么不行。
        # 把每只的原因列出来，并在能算出替代起点时给出 `suggest_start`
        # （前端可以做成「改用 X 起算」的一键按钮）。
        reasons = []
        for r in rows:
            if not r.get("ok"):
                reasons.append(f"{r.get('label') or r.get('ticker')}：{r.get('error') or '取不到行情'}")
        detail = "；".join(reasons) if reasons else "两只都没取到行情。"
        cands = [r["suggest_start"] for r in rows if r.get("suggest_start")]
        return {"ok": False,
                "error": f"能取到行情的标的不足两只。{detail}",
                "suggest_start": max(cands) if cands else None,
                "rows": rows}

    # 两条曲线各自 length 不同（交易日历不同），所以横轴用**日期字符串**，
    # 而不是下标对齐 —— 下标对齐会把「10 月 1 日」和「10 月 8 日」画在同一个 x 上。
    lo_date = max(r["start"] for r in ok_rows)
    hi_date = min(r["end"] for r in ok_rows)
    if lo_date >= hi_date:
        return {"ok": False,
                "error": f"两只标的没有重叠的交易区间（{lo_date} ~ {hi_date}）。",
                "rows": rows}

    # 注意：`run_one` 已把美股按汇率折成人民币，所以这里所有 `currency` 都是 CNY。
    # 「是否混币种」必须看**原始计价币种**（`quote_currency`），
    # 否则永远得到 same_currency=True，页面上「已按汇率折算」那句提示就再也不会出现。
    orig_curs = {r.get("quote_currency") or r.get("currency") for r in ok_rows}
    same_ccy = len(orig_curs) == 1

    series = []
    for r in ok_rows:
        d = r["_dates"]
        c = r["_closes"]
        i0 = next((i for i, x in enumerate(d) if x >= lo_date), None)
        i1 = next((i for i, x in enumerate(d) if x > hi_date), len(d)) - 1
        if i0 is None or i1 <= i0:
            continue
        base = c[i0]

        # ★ 指标必须按**切片后的窗口**重算，不能直接沿用 `run_one` 的 `value`。
        #
        # 两只票的交易日历不一定一样长：实测 NVDA 的数据比 MU 多一天（10-21），
        # 于是 `hi_date = min(end)` 只到 10-20，曲线切到 10-20，而 `value` 仍是
        # NVDA 在 10-21 的值 —— 卡片上写 1.41 亿、动画最后停在 1.37 亿，差 348 万。
        # 用户看到的就是「动画演完和数字对不上」。
        # 以切片窗口为准，两边就一定自洽（也和标题里的「至 hi_date」一致）。
        bv = r.get("bookValue") or []
        iv = r.get("investedSeries") or []
        value_at_end = bv[i1] if i1 < len(bv) else r.get("value")
        invested_at_end = iv[i1] if i1 < len(iv) else r.get("invested")
        try:
            day_span = (date.fromisoformat(d[i1]) - date.fromisoformat(d[i0])).days
        except (ValueError, IndexError):
            day_span = 0
        m_slice = _metrics(value_at_end, invested_at_end, day_span)

        # ⚠ 这里**不能再折一次汇率**。
        # `run_one` 已经在源头把美股价格乘过汇率了（见它里面的 `px = [p * rate ...]`），
        # 返回的 `bookValue` / `value` 本来就是人民币。这里再乘一遍就是双重折算，
        # 数字会凭空放大 6.68 倍（实测踩过：MU 期末从 57.46 万变成 383 万）。
        # 所以 `currency` 统一按「折算后的显示币种」标 CNY，`orig_currency`
        # 保留买卖时的真实币种（美股 USD），只用于说明与展示。
        orig_cur = r.get("quote_currency") or r.get("currency") or "CNY"
        show_cur = r.get("currency") or orig_cur

        series.append({
            "ticker": r["ticker"],
            "name": r.get("name") or "",
            "label": r.get("label") or r["ticker"],
            "currency": show_cur,
            "orig_currency": orig_cur,
            "converted": orig_cur != show_cur,
            "dates": d[i0:i1 + 1],
            "curve": [round(x / base * 100, 4) for x in c[i0:i1 + 1]],
            "bookValue": (r.get("bookValue") or [])[i0:i1 + 1],
            "investedSeries": (r.get("investedSeries") or [])[i0:i1 + 1],
            "maxDrawdown": r.get("maxDrawdown"),
            # 用切片窗口重算过的指标（见上面的说明：不能用 run_one 的期末值）
            "return_pct": m_slice.get("return_pct"),
            "value": m_slice.get("value"),
            "invested": m_slice.get("invested"),
            "cagr": m_slice.get("cagr"),
            "profit": m_slice.get("profit"),
        })

    winner = max(ok_rows, key=lambda r: r["return_pct"] if r["return_pct"] is not None else -1e9)
    loser = min(ok_rows, key=lambda r: r["return_pct"] if r["return_pct"] is not None else 1e9)
    w_ret, l_ret = winner["return_pct"], loser["return_pct"]

    # 「多赚 N 个百分点」这句话在**两边都亏**时是错的：亏 12% 相对亏 15%
    # 不是「多赚」。措辞必须由后端按数据给出，不能让前端硬拼一个词。
    if w_ret is None or l_ret is None:
        verdict = ""
    elif w_ret > 0 and l_ret >= 0:
        verdict = f"{winner['ticker']} 多赚 {w_ret - l_ret:.2f} 个百分点"
    elif w_ret > 0 > l_ret:
        verdict = f"{winner['ticker']} 赚钱、{loser['ticker']} 亏钱，相差 {w_ret - l_ret:.2f} 个百分点"
    elif w_ret <= 0:
        verdict = (f"两只都在亏，{loser['ticker']} 亏得更多"
                   f"（{winner['ticker']} {w_ret:.2f}% vs {loser['ticker']} {l_ret:.2f}%）")
    else:
        verdict = f"{winner['ticker']} 少亏 {w_ret - l_ret:.2f} 个百分点"

    # 「共同起点是谁决定的」要能明说。用户选了 2026-01、结果从 2026-07 开始，
    # 不解释的话看起来就像工具算错了 —— 其实是长鑫 7 月才上市。
    # 只点名**真正晚上市**的那只：把有更早数据的标的也列进去，等于说错。
    start_note = ""
    if align_reason:
        # ① 的调整（起点不可用 → 挪到双方都能用的最早日期）优先说明：
        # 它才是用户最需要知道的那件事（「我选的 2006 为什么变成 2009」）。
        start_note = align_reason
    elif start_aligned and late_names and early_names:
        start_note = (f"{'/'.join(late_names)} 的行情从 {lo_date} 才开始（上市较晚），"
                      f"为保证区间一致，{'/'.join(early_names)} 也只从 {lo_date} 起算。")

    return {
        "ok": True,
        "mode": "dca" if str(mode).lower() in ("dca", "monthly", "定投") else "lump",
        "amount": float(amount),
        "start": lo_date,
        "end": hi_date,
        "requested_start": requested_start,
        "include_dividends": False,
        "same_currency": same_ccy,
        "display_currency": "CNY",
        "currency": "CNY",
        "rows": rows,
        "series": series,
        "best": {"ticker": winner["ticker"], "return_pct": w_ret},
        "worst": {"ticker": loser["ticker"], "return_pct": l_ret},
        "verdict": verdict,
        "gap_pct": (round(w_ret - l_ret, 2)
                    if w_ret is not None and l_ret is not None else None),
        "fx": fx,
        "aligned_start": lo_date if start_aligned else None,
        "start_note": start_note,
        "disclaimer": DISCLAIMER,
        "note": "投入和市值统一为人民币；美元买入与估值均使用本次汇率，未模拟历史汇率波动。",
    }
