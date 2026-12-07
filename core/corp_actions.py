# -*- coding: utf-8 -*-
"""
复权因子：拆股事件表 + 累计因子，持久化到磁盘。

为什么需要这个模块，而不是继续用 `detect_splits()` 的断崖检测
--------------------------------------------------------------
`quotes.detect_splits()` 只看「相邻两天收盘价之比接近 1/2、1/4、1/10」。
它有三个治不好的毛病（2026-10-20 实测）：

1. **长区间必漏。** 一次拆股 10:1 当年被正确处理，但那是**当次**数据里看到的；
   缓存重取、数据源换了起始日，就会漏掉落在区间外的那次。
2. **拆股当天本身涨跌 5% 就会漏。** 10:1 拆股当天如果跌 5%，
   实际比例是 9.5，相对 10 的误差 5% —— `_SPLIT_TOLERANCE = 0.08` 能救；
   但若当天跌 10%，比例变成 9.0，误差 10% > 8%，这次拆股就被静默吞掉，
   整条历史线出现一个 10 倍的断崖。
3. **分红除息与拆股分不开。** 分红除息日价格通常跌 1%~5%，
   乘上任何比例都碰不到 2/3/4/10，所以不会被误判成拆股；
   但它会让「按跳变推断」的链条更脆弱。

所以这里把**已知事件**（人工核对过的拆股表）单独存成一份 JSON，
和「从数据里推断的」分开：已知的优先，推断的只作补充，
并且在返回值里如实标出每条事件是 `known` 还是 `inferred`。

数量口径：**复权后的成交量**才和价格口径自洽
------------------------------------------------
拆股前的老价格被除以拆股比例，那么同一时期的成交量就必须**乘**同一比例，
否则「成交额 = 价 × 量」会在断崖处对不上。`quotes.apply_split_adjustment`
已经这样做了，这里保持一致。

对回测的意义
------------
回测算的是「多少钱变成多少钱」，**只看价格比例**，所以只要复权一致，
用前复权价还是后复权价，收益率完全相同。这里用前复权（保持最新价是真实价），
与 `quotes` 现有口径一致，前端 K 线不会因为这次改动而变化。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from core import quotes

ROOT = Path(__file__).resolve().parents[1]
FACTOR_DIR = ROOT / "data" / "factors"

# 人工核对过的拆股事件：{代码: {日期: 比例}}，比例 = 拆前股数 / 拆后股数
# （10:1 拆股写 10）。日期取**除权日**（新价生效的第一个交易日）。
#
# 只放**能确认**的。不确定的宁可不写：漏掉一条会表现为「断崖」，
# 多写一条会表现为「凭空翻倍」，后者更难发现。
KNOWN_SPLITS: dict[str, dict[str, float]] = {
    "AAPL": {
        "1987-06-16": 2, "2000-06-21": 2, "2005-02-28": 2,
        "2014-06-09": 7, "2020-08-31": 4,
    },
    "NVDA": {
        "2000-06-28": 2, "2001-09-04": 2, "2006-04-10": 2,
        "2007-09-13": 1.5, "2012-05-14": 1.5, "2021-07-20": 4,
        "2024-06-10": 10,
    },
    "TSLA": {"2020-08-31": 5, "2022-08-25": 3},
    "AMZN": {"1998-06-02": 2, "1999-01-05": 3, "1999-09-02": 2, "2022-06-06": 20},
    "GOOGL": {"2014-04-03": 2, "2022-07-18": 20},
    "GOOG": {"2014-04-03": 2, "2022-07-18": 20},
    "MSFT": {"1990-04-16": 3, "1991-06-27": 1.5, "1992-06-15": 1.5,
             "1994-05-23": 2, "1996-12-09": 2, "1998-02-23": 2, "2003-02-18": 2},
    "KO": {"1990-05-08": 2, "1996-05-06": 2, "2012-08-13": 2},
    "META": {},
    "AMD": {"2000-08-15": 2},
    "INTC": {"1993-06-14": 2, "1995-06-05": 2, "1997-05-12": 2, "1999-04-12": 2},
    "MU": {"2000-06-02": 2},
    # Broadcom 2024-07-15 进行 10:1 拆股。漏掉这一条时，拆股前约 1700 美元
    # 与拆股后约 170 美元会被直接连成一条曲线，回测表现为约 -90% 的虚假暴跌。
    "AVGO": {"2024-07-15": 10},
}

_LOCK = threading.Lock()
_MEM: dict[str, tuple[float, dict]] = {}
_TTL = 6 * 3600


def _cache_path(ticker: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in ticker.upper())
    return FACTOR_DIR / f"{safe}.json"


def market_of(ticker: str) -> str:
    """粗分市场：A 股（sh/sz 前缀 + 6 位数字）/ 美股 / 未知。"""
    t = (ticker or "").strip().lower()
    if t.startswith(("sh", "sz", "bj")):
        return "cn"
    if t.isdigit() and len(t) == 6:
        return "cn"
    return "us"


def known_splits(ticker: str, market: str | None = None) -> dict[str, float]:
    """该标的已知拆股事件（只对美股有意义；A 股送转由数据源自己复权）。"""
    if (market or market_of(ticker)) != "us":
        return {}
    base = ticker.upper()
    return dict(KNOWN_SPLITS.get(base, {}))


def collect(ticker: str, df, market: str | None = None) -> list[dict]:
    """
    汇总该标的的拆股事件：已知表优先，数据断崖作补充。

    返回 [{"date","ratio","origin"}]，按日期升序。
    同一天既有已知又有推断时，只保留 `known` —— 一份事件不能记两遍。
    """
    mkt = market or market_of(ticker)
    events: dict[str, dict] = {}
    for d, r in known_splits(ticker, mkt).items():
        events[d] = {"date": d, "ratio": float(r), "origin": "known"}

    if df is not None and not df.empty:
        for s in quotes.detect_splits(df):
            if s["date"] not in events:
                events[s["date"]] = {"date": s["date"], "ratio": float(s["ratio"]),
                                     "origin": "inferred"}
    return sorted(events.values(), key=lambda e: e["date"])


def cumulative_factors(dates: list[str], events: list[dict]) -> list[float]:
    """
    每天的**累计复权因子**（前复权口径）：该日价格要除以这个数。

    「该日早于某次除权日」才受影响 —— 除权日当天及之前的价格是旧口径，
    从除权日起用新口径。注意是 `< 除权日`，不是 `<=`：
    除权日当天已经是拆后价，不能再除一次（这是最常见的差一错）。
    """
    out = []
    for d in dates:
        f = 1.0
        for e in events:
            if d < e["date"]:
                f *= e["ratio"]
        out.append(f)
    return out


def build(ticker: str, df, market: str | None = None) -> dict:
    """
    把复权事件与因子算出来，带来源，并落盘缓存。

    返回 {ticker, market, events[], factors[], saved_to, fetched_at}。
    `factors` 与 df 的 date 一一对应；df 为空时返回空列表。
    """
    events = collect(ticker, df, market)
    dates = df["date"].tolist() if df is not None and not df.empty else []
    factors = cumulative_factors(dates, events)
    payload = {
        "ticker": ticker.upper(),
        "market": market or market_of(ticker),
        "events": events,
        "factors": [round(f, 8) for f in factors],
        "dates": dates,
        "fetched_at": time.time(),
        "note": "前复权因子：该日价格 ÷ factor。仅用于让长区间收益可比，不改变最新价。",
    }
    try:
        FACTOR_DIR.mkdir(parents=True, exist_ok=True)
        p = _cache_path(ticker)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
        payload["saved_to"] = str(p.relative_to(ROOT))
    except Exception:                                          # noqa: BLE001
        payload["saved_to"] = None
    _MEM[ticker.upper()] = (time.time(), payload)
    return payload


def cached(ticker: str) -> dict | None:
    """只读缓存：内存 → 磁盘。绝不联网。"""
    t = ticker.upper()
    hit = _MEM.get(t)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    p = _cache_path(t)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    _MEM[t] = (time.time(), data)
    return data


def adjusted_series(ticker: str, df, market: str | None = None):
    """
    返回 (复权后的 df, 事件列表)。内部就是 `quotes.apply_split_adjustment`
    的同一套算法，但事件来源换成「已知表 + 推断」的合集。
    """
    events = collect(ticker, df, market)
    return quotes.apply_split_adjustment(df, events), events
