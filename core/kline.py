# -*- coding: utf-8 -*-
"""
K 线周期：日 / 周 / 月 / 季 / 年 / 15 分 / 60 分，以及自定义周期。

为什么单独一个模块
------------------
`quotes.py` 已经 1700 多行，再往里塞「周期换算 + 分钟线」会彻底读不动。
这里只管一件事：**把「用户选了哪个周期」翻译成一份 K 线数据**，
至于日线本身怎么取、怎么前复权、怎么缓存，仍然归 `quotes.get_price_history`。

三条取数路径
------------
| 周期 | 来源 | 说明 |
|---|---|---|
| 日 | 腾讯 / 新浪 / yfinance（走 `quotes`） | 已有链路，不动 |
| 周 / 月 / 季 / 年 / N 日 | **日线重采样** | 本地聚合，不新增网络请求 |
| 15 分 / 60 分 / N 分钟 | 新浪 `US_MinKService.getMinK` | 只有这个源给美股分钟线 |

为什么周/月/季/年要自己重采样，而不是直接要源站的周线
------------------------------------------------------
腾讯的 `usfqkline` 传 `week` / `month` 实测**只返回 1 根**（参数被忽略，
走的是「起止区间」语义），用它画出来就是一条竖线。而日线是现成的、
已经做过拆股前复权的，按日历分组聚合出来的周/月/季/年线**口径必然自洽**：
开=首根开、高=区间最高、低=区间最低、收=末根收、量=求和。

顺带一个好处：季线和年线不需要任何额外请求，点一下就能出来。

分钟线的两个硬约束（都是实测出来的，别当成 bug）
------------------------------------------------
1. **新浪只给到 1023 根**（接口上限），所以 5 分≈10 天、15 分≈2 个月、
   30 分≈4 个月、60 分≈7 个月。想看得更远，只能换源。
2. **时间戳是美国东部时间**，不是北京时间。刻度上保持原样（09:30 开盘一眼就懂），
   由前端在说明里写清楚，不做时区换算 —— 换完之后横轴变成 21:30~04:00，
   跨年跨月还得处理夏令时，得不偿失。

分钟线**没有做拆股前复权**：新浪这个接口返回的是当时的价格。它在两三个月
这个尺度上影响很小，但确实不是复权价 —— 这一点在接口返回里如实标出来
（`adjusted: false`），前端会显示。
"""

from __future__ import annotations

import json
import re
import threading
import time

import pandas as pd

from core import http, quotes

# 一分钟线能拿多少根（新浪接口上限）。留一点余量，别把 1023 写死进逻辑。
_MIN_LIMIT = 1023

# 新浪支持的分钟粒度。自定义分钟数会先落到**不超过它的最大粒度**上再聚合，
# 例如 45 分 → 用 15 分图 3 根合 1 根，而不是拿 5 分图去凑 9 根
# （5 分图只有 10 天历史，45 分图理应能看两个多月）。
_BASE_MINS = (5, 15, 30, 60)

# 周期键 → 中文名。前端只认这几个键，自定义周期另算。
TF_LABEL = {
    "d": "日K",
    "w": "周K",
    "m": "月K",
    "q": "季K",
    "y": "年K",
    "m15": "15 分",
    "m60": "60 分",
}

# 用户可能传进来的各种写法，统一收口到上面的键
_ALIASES = {
    "d": "d", "day": "d", "1d": "d", "daily": "d", "日": "d", "日k": "d", "日线": "d",
    "w": "w", "week": "w", "weekly": "w", "周": "w", "周k": "w", "周线": "w",
    "m": "m", "month": "m", "monthly": "m", "月": "m", "月k": "m", "月线": "m",
    "q": "q", "quarter": "q", "季度": "q", "季": "q", "季k": "q", "季线": "q",
    "y": "y", "year": "y", "yearly": "y", "年": "y", "年k": "y", "年线": "y",
    "m15": "m15", "15m": "m15", "15": "m15", "15分": "m15", "15min": "m15",
    "m30": "m30", "30m": "m30", "30": "m30", "30分": "m30",
    "m60": "m60", "60m": "m60", "60": "m60", "60分": "m60", "1h": "m60",
    "h": "m60", "小时": "m60", "小时k": "m60",
    "m5": "m5", "5m": "m5", "5": "m5", "5分": "m5",
}

_CUSTOM = re.compile(r"^c(\d+)([dm])$", re.I)

# 分钟 K 短缓存。它比日线变得快，但也不至于每秒去拉一次 ——
# 页面上真正逐秒跳动的是报价行，不是这根 K 线。
_MIN_TTL = 60
_MIN_LOCK = threading.Lock()
_MIN_CACHE: dict[str, tuple[float, list[dict]]] = {}


# =====================================================================
# 一、周期解析
# =====================================================================

def parse_tf(raw: str) -> dict:
    """
    把「用户说的周期」解析成一份结构化说明。

    返回：
        key     d / w / m / q / y / m5 / m15 / m30 / m60 / cNd / cNm
        kind    "day"（日线重采样）或 "min"（分钟线）
        label   给人看的名字，比如「周K」「45 分」「3 日」
        n       聚合倍数：日线按 n 根合 1 根、分钟线按 n×base 分钟合 1 根
        bucket  日历分组方式：d / w / m / q / y / ndays
        base    分钟线的基础粒度（5/15/30/60）
        intraday 是否分钟级

    无法识别时**回落到日线**并带上 `warn` —— 宁可画一张日线，
    也不要给用户一张空图然后不说原因。
    """
    s = (raw or "").strip().lower()
    if not s:
        return {"key": "d", "kind": "day", "label": TF_LABEL["d"], "n": 1,
                "bucket": "d", "base": None, "intraday": False, "warn": ""}

    m = _CUSTOM.match(s)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        if unit == "d":
            n = max(1, min(n, 400))    # 400 根合 1 根已经毫无意义，别装作支持
            return {"key": f"c{n}d", "kind": "day", "label": f"{n} 日",
                    "n": n, "bucket": "ndays" if n > 1 else "d",
                    "base": None, "intraday": False, "warn": ""}
        # 分钟数先落到 5 的整数倍上：新浪只给 5/15/30/60，聚合只能是整数倍。
        # 用户写 7 分，就老老实实说「已按 5 分显示」，而不是拿 5 分图冒充 7 分。
        want = max(5, min(n, 400))
        snapped = max(5, min(400, round(want / 5) * 5))
        base = _pick_base(snapped)
        warn = ""
        if snapped != n:
            warn = f"分钟周期只能是 5 的整数倍，已按 {snapped} 分显示"
        return {"key": f"c{snapped}m", "kind": "min", "label": f"{snapped} 分",
                "n": snapped // base, "bucket": "min", "base": base,
                "intraday": True, "warn": warn}

    key = _ALIASES.get(s)
    if not key:
        return {"key": "d", "kind": "day", "label": TF_LABEL["d"], "n": 1,
                "bucket": "d", "base": None, "intraday": False,
                "warn": f"不认识的周期「{raw}」，已按日K 显示"}

    if key in ("d", "w", "m", "q", "y"):
        return {"key": key, "kind": "day", "label": TF_LABEL[key], "n": 1,
                "bucket": key, "base": None, "intraday": False, "warn": ""}

    base = int(key[1:])
    return {"key": key, "kind": "min", "label": TF_LABEL.get(key, f"{base} 分"),
            "n": 1, "bucket": "min", "base": base, "intraday": True, "warn": ""}


def _pick_base(n: int) -> int:
    """自定义 N 分钟 → 用哪个基础粒度最划算：不超过 n 且**能整除** n 的最大粒度。

    要求整除是关键。不要求的话 45 分会挑到 30 分（30 ≤ 45），但 45/30 除不尽，
    聚合出来每根代表 30 分钟却标着 45 分 —— 那是错的数据，不是粗糙的数据。
    """
    for b in reversed(_BASE_MINS):
        if b <= n and n % b == 0:
            return b
    return _BASE_MINS[0]


# =====================================================================
# 二、日线重采样
# =====================================================================

def _bucket_of(date_str: str, bucket: str) -> str:
    """
    一根日线属于哪个桶。

    `date` 形如 `2026-10-16`（腾讯/新浪的日线都是这个格式）。
    解析失败时返回空串，调用方会把它单独成桶 —— 宁可多一根，
    也不要把解析不了的行悄悄并进隔壁。
    """
    s = str(date_str)[:10]
    if bucket in ("w", "m", "q", "y"):
        try:
            y, mo, d = s.split("-")
            y, mo, d = int(y), int(mo), int(d)
        except ValueError:
            return s
        if bucket == "y":
            return f"{y}"
        if bucket == "q":
            return f"{y}Q{(mo - 1) // 3 + 1}"
        if bucket == "m":
            return f"{y}-{mo:02d}"
        # ISO 周：跨年那一周要按 ISO 年算，否则 12-31 和 01-01 会被拆到两个桶
        iso = pd.Timestamp(year=y, month=mo, day=d).isocalendar()
        return f"{iso.year}W{iso.week:02d}"
    return s


def resample(df: pd.DataFrame, bucket: str, n: int = 1) -> pd.DataFrame:
    """
    日线 → 周/月/季/年/N 日线。**这是本地聚合，不发任何请求。**

    聚合口径是行业标准的那一套：
        开 = 区间第一根的开
        高 = 区间最高的高
        低 = 区间最低的低
        收 = 区间最后一根的收
        量 = 区间求和
    日期标签用**区间最后一根的交易日期**（周线标周五、月线标月末那天），
    这是各家行情软件的统一做法 —— 用区间第一天当标签会让「本周还没走完」
    的那根看起来像上周。

    `bucket == "ndays"` 时按**行数**分组（每 n 根合 1 根），用于「3 日K」
    这类自定义周期。它按交易日数算，不按自然日，这一点和主流行情软件一致。
    """
    if df.empty:
        return df
    if bucket == "d":
        return df.reset_index(drop=True)
    if bucket == "ndays" or bucket == "min":
        step = max(1, n)
        group = [i // step for i in range(len(df))]
    else:
        # 键变化就换桶（而不是 groupby(键)）。日线本来就按时间排好，
        # 同一桶的行一定相邻；用「相邻同键」判定，万一有两段数据拼在一起
        # 也不会把相隔很远的同名桶合成一根 —— 那根 K 线的开收高低会全错。
        keys = [_bucket_of(d, bucket) for d in df["date"]]
        group = []
        gid = -1
        prev = object()
        for k in keys:
            if k != prev:
                gid += 1
                prev = k
            group.append(gid)

    rows = []
    start = 0
    for i in range(1, len(df) + 1):
        if i == len(df) or group[i] != group[start]:
            chunk = df.iloc[start:i]
            rows.append({
                "date": chunk["date"].iloc[-1],
                "open": float(chunk["open"].iloc[0]),
                "close": float(chunk["close"].iloc[-1]),
                "high": float(chunk["high"].max()),
                "low": float(chunk["low"].min()),
                "volume": float(chunk["volume"].sum()),
            })
            start = i
    return pd.DataFrame(rows, columns=["date", "open", "close", "high", "low", "volume"])


# =====================================================================
# 三、分钟线（新浪）
# =====================================================================

def _clip_bars(period: str, bucket: str, n: int = 1) -> int | None:
    """
    「时间区间 → 该留几根」。`period == "max"` 时返回 None 表示不裁。

    为什么每张表都要单独一张，而不是拿日线根数除以换算系数
    ------------------------------------------------------
    踩过这个坑：一开始只有一张**日线**根数表（1y: 252），周线也套它，
    于是「周线 1 年」被裁成 504 根 = **10 年**；反过来，如果拿 252/5=50
    去算周线，又会因为一年实际有 52 周而不准。

    所以这里按周期各写一张（都是按「一年该有几根」这个朴素常识定的）：
        周 52、月 12、季 4、年 1 —— 再乘年数，末尾留一根余量。
    数字不需要精确到个位，用户看的是「大概一年」，多一根少一根都不影响判断；
    但**把周线当日子裁**是真错，必须避免。
    """
    if period == "max":
        return None

    _YEARS = {"1m": 1 / 12, "3m": 0.25, "6m": 0.5,
              "1y": 1, "2y": 2, "3y": 3, "5y": 5, "10y": 10}
    yrs = _YEARS.get(period, 2)

    if bucket == "ndays":
        # N 日线：一年 252 个交易日，每 n 根合一
        return max(1, int(252 * yrs / max(1, n)) + 1)

    _PER_YEAR = {"w": 52, "m": 12, "q": 4, "y": 1}
    per = _PER_YEAR.get(bucket)
    if not per:
        return None
    return max(1, int(round(per * yrs)) + 1)


# 兼容旧调用：早先这里只有一张周线表
_WEEK_BARS = {"1m": 5, "3m": 14, "6m": 27, "1y": 53,
              "2y": 105, "3y": 157, "5y": 262, "10y": 523}

_MIN_URL = "https://stock.finance.sina.com.cn/usstock/api/jsonp_v2.php/x=/US_MinKService.getMinK"
_JSONP_ARRAY = re.compile(r"\(\s*(\[.*\])\s*\)", re.S)


def _parse_min_k(text: str) -> list[dict]:
    """
    解析新浪的 JSONP：`/*<script>...</script>*/ x=([{...},{...}]);`

    返回的是原始条目（d/o/h/l/c/v/a），**顺序保持原样**（接口就是按时间正序）。
    """
    m = _JSONP_ARRAY.search(text or "")
    if not m:
        return []
    try:
        arr = json.loads(m.group(1))
    except (ValueError, TypeError):
        return []
    out = []
    for it in arr:
        try:
            out.append({
                "date": str(it["d"]),
                "open": float(it["o"]),
                "high": float(it["h"]),
                "low": float(it["l"]),
                "close": float(it["c"]),
                "volume": float(it["v"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return out


def fetch_min_k(ticker: str, base: int, force: bool = False) -> list[dict]:
    """
    取分钟 K。`base` ∈ {5, 15, 30, 60}。

    带 60 秒内存缓存：切换周期时来回点两下，不该打两次请求。
    失败时**返回空列表 + 抛出原因交给上层**（上层会如实告诉用户
    「这个周期取不到」，而不是画一张空图）。
    """
    base = base if base in _BASE_MINS else 15
    key = f"{(ticker or '').upper()}:{base}"
    now = time.time()
    with _MIN_LOCK:
        hit = _MIN_CACHE.get(key)
        if hit and not force and now - hit[0] < _MIN_TTL:
            return list(hit[1])

    last_err = ""
    for sym in quotes.symbol_variants(ticker):
        try:
            r = http.get(_MIN_URL, params={"symbol": sym, "type": str(base)},
                         referer="https://finance.sina.com.cn/", timeout=15,
                         retries=1)
            rows = _parse_min_k(r.text)
        except Exception as exc:                               # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
            continue
        if rows:
            with _MIN_LOCK:
                _MIN_CACHE[key] = (time.time(), list(rows))
            return rows
        last_err = last_err or "接口没有返回可解析的分钟线"
    raise RuntimeError(f"分钟线取不到（{last_err or '未知原因'}）")


# =====================================================================
# 四、对外主入口
# =====================================================================

def get_kline(ticker: str, tf: str = "d", period: str = "2y",
              provenance: dict | None = None) -> dict:
    """
    按周期取一份 K 线，返回**给前端直接吃**的结构。

    返回：
        dates / ohlc / volume   与原来 /api/price 完全一致（前端不用改老逻辑）
        tf / tf_label / intraday / adjusted / bar_count
        source / note / warn

    `provenance` 会原样透传给 `quotes.get_price_history`，用于回答
    「这份数据是联网取的还是读的缓存」。
    """
    spec = parse_tf(tf)
    prov = provenance if provenance is not None else {}

    if spec["intraday"]:
        rows = fetch_min_k(ticker, spec["base"])
        df = pd.DataFrame(rows, columns=["date", "open", "close", "high", "low", "volume"])
        if spec["n"] > 1:
            df = resample(df, "min", spec["n"])
        # 分钟线不裁剪 period：源站只给固定根数，再裁只会更少
        prov["from_cache"] = False
        note = (f"{spec['label']}按 {spec['base']} 分钟线聚合"
                if spec["n"] > 1 else f"新浪 {spec['base']} 分钟线")
        return {
            "spec": spec,
            "df": df.reset_index(drop=True),
            "source": f"sina-{spec['base']}m",
            "note": note + f"，最多 {_MIN_LIMIT} 根；时间为美国东部时间",
            "adjusted": False,
            "warn": spec["warn"],
            "intraday": True,
        }

    # 日线及以上：先拿**完整**日线，再重采样、再裁剪。
    # 反过来（先裁再聚合）会让周线在 1 年视图下只剩 52 根里的一小截，
    # 而实际上用户想看的是「最近 1 年的每一周」。
    need_max = spec["bucket"] != "d"
    df = quotes.get_price_history(ticker, period="max" if need_max else period,
                                  provenance=prov)
    if df.empty:
        return {"spec": spec, "df": df, "source": "", "note": "",
                "adjusted": True, "warn": spec["warn"], "intraday": False}

    if spec["bucket"] != "d":
        df = resample(df, spec["bucket"], spec["n"])
        # 先聚合再裁剪：反过来的话「周线 2 年」会只剩一小截
        keep = _clip_bars(period, spec["bucket"], spec["n"])
        if keep:
            df = df.tail(keep).reset_index(drop=True)

    return {
        "spec": spec,
        "df": df.reset_index(drop=True),
        "source": (quotes.price_freshness(ticker) or {}).get("source") or "",
        "note": "由日线按区间聚合（开=首根开、高=最高、低=最低、收=末根收、量=求和）"
                if spec["bucket"] != "d" else "",
        "adjusted": True,
        "warn": spec["warn"],
        "intraday": False,
    }
