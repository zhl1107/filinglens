"""
二、行情数据层

数据源优先级（全部免费、无需 API Key）：
  1. 新浪美股日 K   —— 国内直连稳定，返回 1999 年至今的完整历史
  2. 腾讯美股日 K   —— 备用
  3. yfinance       —— 备用，需要代理，且经常被 Yahoo 限流

重要：新浪返回的是**不复权**数据。NVDA 在 2021-07-20 拆 4:1、
2024-06-10 拆 10:1，不复权直接画图会出现断崖。所以这里自己做前复权：
按相邻交易日价格比检测拆股，再把历史价格按累计比例调整。

财报发布日直接取 SEC 的定期报告提交日 —— 我们本来就要拉 SEC 数据，
不额外引入依赖，来源也更权威。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

from . import http, market_clock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
PRICE_CACHE = DATA_DIR / "price"
EARN_CACHE = DATA_DIR / "earnings"
PRICE_CACHE.mkdir(parents=True, exist_ok=True)
EARN_CACHE.mkdir(parents=True, exist_ok=True)

# 代理与 UA 统一由 core.http 提供。
# PROXY 是海外站（yfinance）用的；国内站一律走 http.direct_session()，
# 那个 session 设了 trust_env=False，不会被环境变量里的代理劫持。
PROXY = http.PROXY

_UA = dict(http._UA)

_EARN_TTL = 24 * 3600       # 财报日期缓存 24 小时

# 行情缓存的时长不写死 —— 跟着美股交易时段走（开盘 1 分钟，休市 30 分钟）。
# 原来固定 6 小时，盘中会出现「K 线最新一根还是几小时前」的假死感。
def price_cache_ttl() -> int:
    return market_clock.market_state().get("ttl_hint") or 300


# 记一下每次真实联网取数用的是哪个源、什么时候取的，供接口如实上报
_FETCH_LOCK = threading.Lock()
_FETCH_INFO: dict[str, dict] = {}

# 同一只票的「正在取数」登记表：让并发请求合并成一次联网。
#
# 为什么需要：切票的瞬间，`/api/quote`（要拿最后一根收盘价当校验锚点）和
# `/api/price`（要画 K 线）会同时请求同一份历史。冷缓存下两边各自拉一遍，
# 实测多花约 2 秒 —— 它们要的本来就是同一份数据。
# 和 `_ANALYSIS_INFLIGHT`（stock_tools）是同一个思路。
_INFLIGHT: dict[str, threading.Event] = {}


def _inflight_begin(ticker: str) -> tuple[bool, threading.Event]:
    """登记「我要取这只票」。返回 (是不是我负责取数, 完成事件)。"""
    with _FETCH_LOCK:
        ev = _INFLIGHT.get(ticker)
        if ev is None:
            ev = threading.Event()
            _INFLIGHT[ticker] = ev
            return True, ev
        return False, ev


def _inflight_end(ticker: str, ev: threading.Event) -> None:
    """取数结束：清登记并唤醒等待者（必须在写完缓存之后调用）。"""
    with _FETCH_LOCK:
        _INFLIGHT.pop(ticker, None)
    ev.set()


# 常见的拆股比例，用于从价格跳变里识别拆股
_SPLIT_RATIOS = (2, 3, 4, 5, 6, 7, 8, 10, 15, 20)
_SPLIT_TOLERANCE = 0.08     # 比例误差容忍度


# ---------- 代码格式归一 ----------


def symbol_variants(ticker: str) -> list[str]:
    """
    美股代码里的「类别股」在不同站点写法不同：
      新浪/雅虎用 BRK.B、BF.B
      腾讯/东财用 BRK_B、BF_B
      另有一种连字符写法 BRK-B
    这里给出所有候选写法，逐个试，命中即用。
    """
    t = (ticker or "").strip().upper()
    if not t:
        return []
    out = [t, t.replace("-", "."), t.replace(".", "-"), t.replace(".", "_"), t.replace("-", "_"), t.replace("_", ".")]
    seen, uniq = set(), []
    for x in out:
        if x and x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


# ---------- 数据源：新浪 ----------


def _sina_fetch_one(symbol: str) -> pd.DataFrame:
    url = "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/x=/US_MinKService.getDailyK"
    r = http.get(
        url,
        params={"symbol": symbol, "___qn": "3"},
        timeout=25,
        retries=1,          # 历史 K 线是慢接口，失败一次值得重试
    )
    r.raise_for_status()

    text = r.text
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < 0:
        return pd.DataFrame()

    rows = json.loads(text[start : end + 1])
    records = []
    for it in rows:
        try:
            records.append(
                {
                    "date": str(it["d"]),
                    "open": float(it["o"]),
                    "close": float(it["c"]),
                    "high": float(it["h"]),
                    "low": float(it["l"]),
                    "volume": float(it.get("v") or 0),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue

    return pd.DataFrame(records, columns=["date", "open", "close", "high", "low", "volume"])


def _sina_fetch(ticker: str) -> pd.DataFrame:
    """逐个尝试代码的各种写法，绕开 BRK-B / BRK.B / BRK_B 的格式坑。"""
    empty = pd.DataFrame(columns=["date", "open", "close", "high", "low", "volume"])
    for sym in symbol_variants(ticker):
        try:
            df = _sina_fetch_one(sym)
        except Exception:
            df = empty
        if not df.empty:
            return df
    return empty


# ---------- 数据源：腾讯（备用）----------


def _tencent_fetch_one(code: str) -> pd.DataFrame:
    url = "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get"
    r = http.get(url, params={"param": f"{code},day,,,1000,qfq"}, timeout=20, retries=1)
    r.raise_for_status()

    node = (r.json().get("data") or {}).get(code) or {}
    arr = node.get("qfqday") or node.get("day") or []

    records = []
    for it in arr:
        if len(it) < 6:
            continue
        try:
            records.append(
                {
                    "date": str(it[0]),
                    "open": float(it[1]),
                    "close": float(it[2]),
                    "high": float(it[3]),
                    "low": float(it[4]),
                    "volume": float(it[5]),
                }
            )
        except (TypeError, ValueError):
            continue

    return pd.DataFrame(records, columns=["date", "open", "close", "high", "low", "volume"])


def _tencent_fetch(ticker: str) -> pd.DataFrame:
    empty = pd.DataFrame(columns=["date", "open", "close", "high", "low", "volume"])
    for sym in symbol_variants(ticker):
        try:
            df = _tencent_fetch_one(f"us{sym}")
        except Exception:
            df = empty
        if not df.empty:
            return df
    return empty


# ---------- 数据源：yfinance（备用）----------


def _yf_fetch(ticker: str, period: str) -> pd.DataFrame:
    if PROXY:
        os.environ.setdefault("HTTP_PROXY", PROXY)
        os.environ.setdefault("HTTPS_PROXY", PROXY)
    import yfinance as yf

    raw = yf.Ticker(ticker.upper()).history(period=period, auto_adjust=False)
    if raw is None or raw.empty:
        return pd.DataFrame()

    df = raw.reset_index()
    df.columns = [str(c).lower().replace(" ", "_") for c in df.columns]
    date_col = "date" if "date" in df.columns else df.columns[0]
    df = df.rename(columns={date_col: "date"})
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    for col in ("open", "close", "high", "low", "volume"):
        if col not in df.columns:
            df[col] = 0.0
    return df[["date", "open", "close", "high", "low", "volume"]]


# ---------- 前复权 ----------


def detect_splits(df: pd.DataFrame) -> list[dict]:
    """
    从价格跳变里检测拆股。

    相邻交易日收盘价之比接近 1/2、1/4、1/10 等常见比例时，判为拆股。
    返回 [{"date": "2024-06-10", "ratio": 10}, ...]，按时间升序。
    """
    if len(df) < 2:
        return []

    closes = df["close"].tolist()
    dates = df["date"].tolist()
    found: list[dict] = []

    for i in range(1, len(closes)):
        prev, cur = closes[i - 1], closes[i]
        if prev <= 0 or cur <= 0:
            continue
        ratio = prev / cur
        for cand in _SPLIT_RATIOS:
            if abs(ratio - cand) / cand <= _SPLIT_TOLERANCE:
                found.append({"date": dates[i], "ratio": cand})
                break

    return found


def apply_split_adjustment(df: pd.DataFrame, splits: list[dict]) -> pd.DataFrame:
    """
    按拆股事件把历史价格调整为前复权口径。

    最新价保持真实值，越往前的历史价格按累计拆分比例缩小，
    这样整条 K 线连续、无断崖。
    """
    if not splits or df.empty:
        return df

    df = df.copy()
    split_dates = [s["date"] for s in splits]
    ratios = [s["ratio"] for s in splits]

    factors = []
    for d in df["date"]:
        # 在某个拆股日之前（含）的行情，都要被之后所有拆股事件调整
        f = 1.0
        for sd, r in zip(split_dates, ratios):
            if d < sd:
                f *= r
        factors.append(f)

    df["_f"] = factors
    for col in ("open", "close", "high", "low"):
        df[col] = (df[col] / df["_f"]).round(3)
    df["volume"] = (df["volume"] * df["_f"]).round(0)
    return df.drop(columns=["_f"])


# ---------- 对外接口 ----------


def price_cache_age(ticker: str) -> float | None:
    """本地行情缓存已经放了多久（秒）；没有缓存返回 None。"""
    f = PRICE_CACHE / f"{ticker.upper()}.json"
    if not f.exists():
        return None
    return time.time() - f.stat().st_mtime


def _cache_mtime(path: Path) -> float | None:
    """缓存文件的写入时刻；文件刚好被删掉也不至于抛异常。"""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _read_price_cache(path: Path) -> tuple[pd.DataFrame, dict]:
    """
    读行情缓存，返回 (K 线, 元信息)。

    两种格式都要认：
      · 旧版是纯数组 `[{date, open, ...}, ...]` —— 那时没存来源
      · 新版是 `{"schema": 2, "source": ..., "fetched_at": ..., "rows": [...]}`
    """
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return pd.DataFrame(), {}

    if isinstance(obj, dict):
        return pd.DataFrame(obj.get("rows") or []), {
            "source": obj.get("source") or "",
            "fetched_at": obj.get("fetched_at"),
        }
    return pd.DataFrame(obj or []), {}


def _write_price_cache(path: Path, df: pd.DataFrame, source: str) -> None:
    """
    写行情缓存，**连「谁给的、什么时候给的」一起存**。

    只存 K 线不存来源的话，进程一重启就再也说不清这份数据是哪来的 ——
    而缓存命中恰恰是最常见的加载路径（用户刷新页面走的就是这里），
    结果是页面上「数据源」那一项常年空着，看着就像来路不明的假数据。
    """
    path.write_text(
        json.dumps(
            {
                "schema": 2,
                "source": source,
                "fetched_at": time.time(),
                "rows": df.to_dict(orient="records"),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


# 少于这个根数就认为「这份行情残缺」，不能当成正常结果用。
# 腾讯的日 K 接口在 count 参数失效时只返回 2 根，是这里的主要防御对象。
_MIN_BARS = 20

_QUOTE_SOURCES = (
    ("sina", lambda t, p: _sina_fetch(t)),
    ("tencent", lambda t, p: _tencent_fetch(t)),
    ("yfinance", lambda t, p: _yf_fetch(t, p)),
)


def _fetch_any(ticker: str, period: str) -> tuple[pd.DataFrame, str, list[str]]:
    """
    按序试各个源，**取行数最多的那一份**，而不是「第一个非空就认」。

    为什么要择优：降级链原来是「谁先返回非空就用谁」，于是新浪偶发失败时，
    腾讯那份只有 2 根的结果会被当成成功，静默地把整张 K 线图缩成 2 根。
    变成「比行数」之后，只要有一个源给了完整历史，就一定用它。

    返回 (数据, 采用的数据源, 各源尝试记录)。全部失败时数据为空表。
    """
    best = pd.DataFrame()
    best_src = ""
    attempts: list[str] = []

    for name, fn in _QUOTE_SOURCES:
        try:
            df = fn(ticker, period)
        except Exception as exc:
            attempts.append(f"{name}: {type(exc).__name__}")
            continue
        if df is None or df.empty:
            attempts.append(f"{name}: 空")
            continue

        attempts.append(f"{name}: {df.shape[0]} 根")
        if df.shape[0] > best.shape[0]:
            best, best_src = df, name

        # 已经拿到一份像样的了，不必再打后面的源（省时间、少触发限流）
        if best.shape[0] >= _MIN_BARS:
            break

    return best, best_src, attempts


def get_price_history(
    ticker: str,
    period: str = "2y",
    use_cache: bool = True,
    adjust: bool = True,
    provenance: dict | None = None,
) -> pd.DataFrame:
    """
    拉日线行情，返回 date / open / close / high / low / volume。

    `provenance` 传一个字典进来，会就地填上「这份数据是哪来的」——
    其中 `from_cache` 是**请求级**的事实（本次是联网取的，还是读的磁盘缓存），
    不能记录在 `_FETCH_INFO` 里：那是按 ticker 存的进程级记录，而同一个请求
    里 `get_splits()` 会再读一次行情、正好命中刚写好的缓存，一覆盖就会让
    「刚刚联网取过」的响应自称「来自本地缓存」。
    """
    ticker = ticker.upper()
    cache_file = PRICE_CACHE / f"{ticker}.json"
    ttl = price_cache_ttl()

    raw = pd.DataFrame()
    used_cache = False
    if use_cache and cache_file.exists() and (price_cache_age(ticker) or 0) < ttl:
        raw, meta = _read_price_cache(cache_file)
        # 缓存本身也可能是残缺的（历史遗留 / 上次降级写进来的）。
        # 残缺缓存一样不能信，当它不存在，重新联网取。
        if raw.shape[0] < _MIN_BARS:
            with _FETCH_LOCK:
                _FETCH_INFO[ticker] = {
                    "source": meta.get("source") or "cache",
                    "at": meta.get("fetched_at") or _cache_mtime(cache_file),
                    "bars": int(raw.shape[0]),
                    "cache_partial": True,
                }
            raw = pd.DataFrame()
        else:
            used_cache = True
            # 命中完整缓存时也必须如实记账。这条分支是最常见的路径
            # （页面刷新、同一天内反复看同一只票），漏记的话「数据源」就是空的。
            with _FETCH_LOCK:
                prev = dict(_FETCH_INFO.get(ticker) or {})
                prev.update({
                    "source": meta.get("source") or prev.get("source") or "cache",
                    "at": meta.get("fetched_at") or prev.get("at")
                          or _cache_mtime(cache_file),
                    "bars": int(raw.shape[0]),
                })
                _FETCH_INFO[ticker] = prev

    if raw.empty:
        # ★ 并发合并：同一只票同一时刻只让一个请求去联网。
        # 后来者等它把缓存写完，直接读 —— 见 `_inflight_begin` 的说明。
        leader, ev = _inflight_begin(ticker)
        try:
            if not leader:
                ev.wait(timeout=25)
                if cache_file.exists():
                    shared, shared_meta = _read_price_cache(cache_file)
                    if shared.shape[0] >= _MIN_BARS:
                        raw = shared
                        used_cache = True
                        with _FETCH_LOCK:
                            prev = dict(_FETCH_INFO.get(ticker) or {})
                            prev.update({
                                "source": shared_meta.get("source") or "cache",
                                "at": shared_meta.get("fetched_at")
                                      or _cache_mtime(cache_file),
                                "bars": int(shared.shape[0]),
                                "shared_fetch": True,
                            })
                            _FETCH_INFO[ticker] = prev

            if raw.empty:
                raw, src, attempts = _fetch_any(ticker, period)
                if not raw.empty:
                    with _FETCH_LOCK:
                        _FETCH_INFO[ticker] = {
                            "source": src,
                            "at": time.time(),
                            "bars": int(raw.shape[0]),
                            "attempts": attempts,
                        }

                # 关键：**不许用残缺数据覆盖一份完整的缓存**。
                # 腾讯那个 K 线接口在 count 参数失效时只会返回 2 根，
                # 如果照单全收并写进缓存，接下来半小时整张图都是 2 根 ——
                # 用户看到的就是「数据是假的」。宁可留着旧的那份。
                if not raw.empty and raw.shape[0] < _MIN_BARS and cache_file.exists():
                    old, old_meta = _read_price_cache(cache_file)
                    if old.shape[0] > raw.shape[0]:
                        with _FETCH_LOCK:
                            info = dict(_FETCH_INFO.get(ticker) or {})
                            info["rejected_source"] = info.get("source")
                            info["rejected_bars"] = int(raw.shape[0])
                            info["source"] = old_meta.get("source") or "cache"
                            info["at"] = old_meta.get("fetched_at") or _cache_mtime(cache_file)
                            info["bars"] = int(old.shape[0])
                            _FETCH_INFO[ticker] = info
                        raw = old
                        used_cache = True
                elif raw.empty and cache_file.exists():
                    # 所有源全挂时，宁可给一份「过期的」缓存并在界面上标明，
                    # 也好过让页面空着 —— 但绝不能假装它是新的（`stale` 会如实上报）。
                    stale_df, stale_meta = _read_price_cache(cache_file)
                    if not stale_df.empty:
                        raw = stale_df
                        used_cache = True
                        with _FETCH_LOCK:
                            info = dict(_FETCH_INFO.get(ticker) or {})
                            info["source"] = stale_meta.get("source") or "cache"
                            info["at"] = stale_meta.get("fetched_at") or _cache_mtime(cache_file)
                            info["bars"] = int(stale_df.shape[0])
                            _FETCH_INFO[ticker] = info

                if not raw.empty and use_cache and not used_cache:
                    # 新取到的数据连来源一起落盘，下次进程重启还说得清出处
                    src_now = (_FETCH_INFO.get(ticker) or {}).get("source") or ""
                    try:
                        _write_price_cache(cache_file, raw, src_now)
                    except Exception:
                        pass
        finally:
            # 必须在**缓存写完之后**才放行等待者；leader 出异常也要放，
            # 否则等待者会一直等到超时（25 秒的空白页比慢一点更糟）。
            if leader:
                _inflight_end(ticker, ev)

    if provenance is not None:
        # 「本次是联网取的」还是「读的磁盘缓存」——只对这一次调用成立，
        # 所以就地交给调用方，而不是塞进 `_FETCH_INFO`（那是进程级的，会被
        # 同一请求里 get_splits() 的第二次读取覆盖）。
        provenance["from_cache"] = used_cache

    if raw.empty:
        return raw

    raw = raw.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    if adjust:
        raw = apply_split_adjustment(raw, detect_splits(raw))

    return _clip_period(raw, period)


def price_freshness(ticker: str) -> dict:
    """
    行情数据的新鲜度，供接口如实上报给前端。

    一个行情页面如果不告诉用户「这份数据是哪一刻的」，再实时也会被当成假数据，
    所以这些字段要在界面上露出来。

    注意这里描述的是**数据本身的来路**（哪个源、什么时候取的、多少根）。
    「本次请求是不是走了缓存」是请求级的事实，由 `get_price_history` 的
    `provenance` 参数给出，不在这里 —— 详见那个函数的说明。
    """
    ticker = ticker.upper()
    ttl = price_cache_ttl()
    age = price_cache_age(ticker)
    with _FETCH_LOCK:
        info = dict(_FETCH_INFO.get(ticker) or {})

    bars = info.get("bars")
    return {
        "cache_age": None if age is None else round(age, 1),
        "ttl": ttl,
        "source": info.get("source", ""),
        "source_at": info.get("at"),
        "bars": bars,
        # 数据源只给了很少几根 —— 大概率是接口异常而不是这只票历史真的短
        "partial": bars is not None and bars < _MIN_BARS,
        # 本次有哪些源被访问过、各返回多少根，排查用
        "attempts": info.get("attempts", []),
        # 有没有哪份残缺结果被我们挡下来过
        "rejected": info.get("rejected_source"),
        # 缓存超过了该有的保鲜期还在被使用 —— 说明联网取数失败了
        "stale": age is not None and age > ttl,
    }


def _clip_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    """按周期裁剪。period 形如 1y / 2y / 5y / max。"""
    if df.empty or period == "max":
        return df.reset_index(drop=True)
    bars = {
        "1m": 22, "3m": 66, "6m": 130,
        "1y": 252, "2y": 504, "3y": 756, "5y": 1260, "10y": 2520,
    }
    return df.tail(bars.get(period, 504)).reset_index(drop=True)


# ---------- A 股行情（回测用）----------
#
# 为什么单独一套取数：回测要的是**长区间前复权价**，和美股 K 线图的诉求不同。
# 新浪的 A 股 K 线接口 `CN_MarketData.getKLineData` 给的就是**前复权价**
# （实测茅台 2001 首日收盘 35.55，现价 1324.97 —— 若未复权，早年不可能这么低），
# 而且一次能拿回全量历史（沪深 300 实测 6011 根，回到 2002 年）。
# 所以这里**不再做任何额外复权** —— 数据源已经复权过了，再叠一层就是二次复权。

_CN_CACHE_TTL = 6 * 3600


def _sina_cn_fetch(symbol: str, datalen: int) -> pd.DataFrame:
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData")
    r = http.get(url, params={"symbol": symbol, "scale": 240, "ma": "no",
                              "datalen": datalen}, timeout=30, retries=1)
    r.raise_for_status()
    body = r.text.strip()
    start, end = body.find("["), body.rfind("]")
    if start < 0 or end < 0:
        return pd.DataFrame()
    rows = json.loads(body[start:end + 1])
    records = []
    for it in rows:
        try:
            records.append({
                "date": str(it["day"])[:10],
                "open": float(it["open"]),
                "close": float(it["close"]),
                "high": float(it["high"]),
                "low": float(it["low"]),
                "volume": float(it.get("volume") or 0),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return pd.DataFrame(records, columns=["date", "open", "close", "high", "low", "volume"])


def get_cn_price_history(symbol: str, period: str = "max",
                         use_cache: bool = True) -> pd.DataFrame:
    """
    A 股 / 国内指数日线（前复权，源自带）。`symbol` 形如 `sh600519` / `sz000001`。

    指数（sh000300 等）同样支持 —— 它们是「定投到底赚多少」最典型的对象。
    返回列与美股一致：date / open / close / high / low / volume。
    """
    sym = (symbol or "").strip().lower()
    if not sym:
        return pd.DataFrame()
    sym = sym.replace(".sh", "").replace(".sz", "").replace(".bj", "") if "." in sym else sym
    if sym.isdigit() and len(sym) == 6:
        sym = ("sh" if sym[0] in "69" else ("bj" if sym[0] in "48" else "sz")) + sym

    cache_file = PRICE_CACHE / f"CN_{sym}.json"
    if use_cache and cache_file.exists():
        try:
            if time.time() - cache_file.stat().st_mtime < _CN_CACHE_TTL:
                df, _ = _read_price_cache(cache_file)
                if not df.empty:
                    return _clip_period(df, period)
        except OSError:
            pass

    try:
        df = _sina_cn_fetch(sym, 10000)
    except Exception:
        df = pd.DataFrame()

    if df.empty and cache_file.exists():
        # 源站挂了就退回旧缓存：回测对「今天差一格」不敏感，
        # 但**不能悄悄用**——回测接口会把数据截止日如实报出去。
        df, _ = _read_price_cache(cache_file)

    if not df.empty:
        df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
        try:
            _write_price_cache(cache_file, df, "sina-cn-qfq")
        except Exception:
            pass
    return _clip_period(df, period)


def get_us_qfq_history(ticker: str, period: str = "max",
                       use_cache: bool = True) -> pd.DataFrame:
    """
    美股**前复权**日线（东财 `fqt=1`）。

    为什么不用现有的 `_sina_fetch`：新浪美股日 K 是**未复权**的原始价
    （实测 AAPL 2020-08-28 收 499.23、08-31 收 129.04，中间隔一次 4:1 拆股
    却直接跳变），拿它算「从某年拿到现在涨了几倍」会把拆股当成暴跌。

    东财 `fqt=1` 已验证正确处理拆股（AAPL 2020-08-28 返回 119.058）。
    两个已知坑，都在下面处理：
      1. `fqt=1` 在**极早期**会把价格除成负数（AAPL 1990~2010 实测全是负数）——
         负价直接丢弃，并且必须登记到 `dropped_bad`，让调用方知道历史被截断。
      2. 个别代码东财没有数据（KO 实测 `rc=100`）—— 返回空表，由调用方降级。
    """
    code = (ticker or "").strip().upper()
    if not code:
        return pd.DataFrame()
    secid = f"105.{code}"

    cache_file = PRICE_CACHE / f"USQ_{code.replace('.', '_')}.json"
    if use_cache and cache_file.exists():
        try:
            if time.time() - cache_file.stat().st_mtime < _CN_CACHE_TTL:
                df, _ = _read_price_cache(cache_file)
                # 缓存同样要过质量门槛：上一版没有这道检查，
                # 已经落盘的坏数据（含大量负价）会一直被读出来。
                if not df.empty and "close" in df.columns:
                    cl = pd.to_numeric(df["close"], errors="coerce")
                    bad_idx = cl.index[cl <= 0]
                    if len(bad_idx):
                        df = df.iloc[int(bad_idx.max()) + 1:].reset_index(drop=True)
                if not df.empty:
                    return _clip_period(df, period)
        except OSError:
            pass

    try:
        r = http.get(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get",
            params={"secid": secid, "klt": "101", "fqt": "1",
                    "beg": "19900101", "end": "20500101",
                    "fields1": "f1,f2,f3,f4,f5,f6",
                    "fields2": "f51,f52,f53,f54,f55,f56",
                    "lmt": "6000"},
            timeout=30, retries=0)
        r.raise_for_status()
        data = (r.json() or {}).get("data") or {}
        lines = data.get("klines") or []
    except Exception:
        # 东财对高频请求会直接断连（实测连续探测后 ConnectionError），
        # 这时**退回新浪原始价 + 已知拆股表自行复权**，见 get_us_qfq_history 说明。
        lines = []

    records = []
    for ln in lines:
        p = str(ln).split(",")
        if len(p) < 6:
            continue
        try:
            records.append({
                "date": p[0][:10],
                "open": float(p[1]),
                "close": float(p[2]),
                "high": float(p[3]),
                "low": float(p[4]),
                "volume": float(p[5]),
            })
        except (TypeError, ValueError):
            continue

    df = pd.DataFrame(records, columns=["date", "open", "close", "high", "low", "volume"])
    if not df.empty:
        df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)

        # ★ 质量门槛：东财 `fqt=1` 在**早期**会把前复权价除成负数
        # （实测 AAPL 1990~2010 共 5239 个非正价，占 56%；NVDA 类似）。
        #
        # 踩过的两个坑：
        #   1. 整份丢弃 → 拆股多的标的（AAPL/NVDA）永远拿不到这个源，
        #      而它其实是**最新、最准**的前复权；MU/QQQ 却完全可用，源质量不均等。
        #   2. 只剔负价 → 起点被悄悄推到 2010 年，「从 2005 年算」变成「从 2010 年算」，
        #      而且 NVDA 那种多次拆股的会算出 127 万 % 这种天文数字。
        #
        # 所以正确做法是：**从最后一个非正价之后开始截取**，并如实记录被截掉的范围，
        # 让上层知道「这个源在 2010 年之前不可用」，而不是假装它有完整历史。
        bad_idx = df.index[df["close"] <= 0]
        if len(bad_idx):
            cut = int(bad_idx.max()) + 1
            dropped_to = str(df["date"].iloc[cut - 1])
            _QFQ_TRUNC[code] = {"dropped_before": dropped_to,
                                "dropped_rows": cut,
                                "note": "该源前复权在早期为负值，已从其后起算"}
            df = df.iloc[cut:].reset_index(drop=True)
        if df.empty:
            return pd.DataFrame()

        try:
            _write_price_cache(cache_file, df, "eastmoney-us-qfq")
        except Exception:
            pass
    elif cache_file.exists():
        df, _ = _read_price_cache(cache_file)

    return _clip_period(df, period)


# 记录哪些标的的东财前复权被截掉了早期一段（供回测接口如实上报）
_QFQ_TRUNC: dict[str, dict] = {}


def qfq_truncation(ticker: str) -> dict | None:
    return _QFQ_TRUNC.get((ticker or "").strip().upper())


def get_earnings_dates(ticker: str, limit: int = 16, use_cache: bool = True) -> list[str]:
    """
    取定期报告提交日，用于标注在 K 线上。

    注意：这是 10-Q / 10-K / 20-F 的提交日，通常比业绩发布会晚几天。

    这一步要访问 SEC，比行情慢得多，所以单独成一个接口，
    不能和 K 线挤在同一个请求里 —— 否则用户要等 SEC 才能看到图。
    """
    ticker = ticker.upper()
    cache_file = EARN_CACHE / f"{ticker}.json"

    if use_cache and cache_file.exists() and time.time() - cache_file.stat().st_mtime < _EARN_TTL:
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    dates: list[str] = []
    try:
        from concurrent.futures import ThreadPoolExecutor

        from core import edgar_client

        forms = ("10-Q", "10-K", "20-F")

        def one(form: str) -> list[str]:
            try:
                return [r.filing_date for r in edgar_client.list_filings(ticker, form=form, limit=12)]
            except Exception:
                return []

        with ThreadPoolExecutor(max_workers=len(forms)) as pool:
            for got in pool.map(one, forms):
                dates.extend(got)
    except Exception:
        return []

    out = sorted(set(dates), reverse=True)[:limit]
    try:
        cache_file.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return out


def get_splits(ticker: str) -> list[dict]:
    """返回检测到的拆股事件，供前端标注。"""
    df = get_price_history(ticker, period="max")
    return detect_splits(df) if not df.empty else []


def to_echarts_ohlc(df: pd.DataFrame) -> list[list]:
    """转成 ECharts candlestick 需要的 [open, close, low, high]。"""
    if df.empty:
        return []
    return df[["open", "close", "low", "high"]].round(3).values.tolist()


# =====================================================================
# 三点五、盘前 / 盘后报价
#
# 为什么单列一块：美股是 T+0，而且有盘前（美东 04:00–09:30）和盘后
# （16:00–20:00）两个延长时段，成交并不小。只给日 K 的话，这两个时段里页面上的
# 数字从头到尾一动不动 —— 用户盯着看很久，只能得出「数据是假的」。
# （日 K 更糟：新浪的日 K 接口连**进行中**的那一根都不返回，要等收盘才写入。）
#
# 来源只有一个：新浪 `hq.sinajs.cn/list=gb_<代码>`（GBK，必须带 Referer）。
# 实测它同时给出常规时段和盘后的价、涨跌幅、时间、成交量。
#
# ⚠️ 这个接口有三个坑，前两个做了防御，第三个是**踩过才知道的**：
#
#   1. **没有列名，纯按位置取值。** 位置错一位就会把「昨收」当成「盘后价」
#      显示出去，而且数字看着完全正常、毫无破绽。下面的位置是照着实测原文
#      一个一个数出来的（tools/probe_ext_base.py），解析完还会做
#      **自洽验算**：价、涨跌幅、涨跌额三者必须和基准价算得通，否则整块丢弃。
#
#   2. **名称字段会过时。** `gb_evo` 返回的名字是 "Eaton Vance Ohio Municipal
#      Income"，但价格 1.42 与腾讯、东财的 Evotec 完全一致 —— 名字是旧的，
#      价是对的。所以**名称绝不能用来做身份校验**（这个坑上一轮真的踩过，
#      当时因为名字不对就把整个接口否决了）。正确做法是拿**独立的价**去锚：
#      见 `_anchor_ok()`。
#
#   3. **延长时段只有「一个」块，不是盘前盘后各一个。** 上一轮看 `[15..18]`
#      这四个位置长得像「价 / 涨跌幅 / 涨跌额 / 时间」，就当成了盘前块。
#      实测它们**恒为 `'0.00'`**（tools/probe_ext_base.py 里对 NVDA / AAPL
#      反复取过），于是盘前时段 `pre` 永远是 None，页面按 `_pick_session()`
#      一路回退去显示**上一交易日的常规收盘价** —— 表现就是「盘前盯着看，
#      价格一位小数都不动，涨跌幅也永远是同一个数」。
#      真相是：盘前和盘后共用 `[21..27]` 这一块，靠 `[24]` 自己的 AM / PM
#      区分是哪一段（盘前是 `Oct 16 04:22AM EDT`，盘后是 `Oct 15 07:59PM EDT`）。
#
# 还有一件必须记下来的事：**延长时段的涨跌基准是 `[1] last`（最近一次常规
# 收盘），不是 `[26] preclose`。** 实测 NVDA 盘前 `ext_price=218.1037`、
# `ext_pct=0.40`，除以 `last=217.23` 得 +0.402% ✓，除以 `preclose=221.30`
# 得 -1.444% ✗。用错基准的话自洽验算会全军覆没，盘前价照样显示不出来。
# =====================================================================

_EXT_LOCK = threading.Lock()
_EXT_CACHE: dict[str, tuple[float, dict]] = {}

# 字段位置，照实测原文数出来的
_Q_LAST = 1          # 最新价（收盘后就是当日收盘价；盘前时段是「昨日收盘」）
_Q_LAST_PCT = 2      # 涨跌幅 %（同样相对 preclose）
_Q_QUOTE_TIME = 3    # 行情时间（北京时间）
_Q_LAST_AMT = 4      # 涨跌额
# [15..18] 实测恒为 '0.00'，**不是**盘前块。这里故意不定义常量：
# 留着名字只会让下一个人再踩一次（见上面第 3 条）。
_Q_EXT = 21          # 延长时段价（盘前与盘后共用）
_Q_EXT_PCT = 22      # 延长时段涨跌幅 %，基准是 [1] last
_Q_EXT_AMT = 23      # 延长时段涨跌额，基准同上
_Q_EXT_TIME = 24     # 延长时段时刻，AM → 盘前、PM → 盘后
_Q_CLOSE_TIME = 25   # 最近一次常规时段收盘时刻
_Q_PRECLOSE = 26     # 再往前一次的常规收盘（**不是**延长时段的涨跌基准）
_Q_EXT_VOL = 27      # 延长时段成交量

# ---------------------------------------------------------------------
# 下面这几个字段是「行情面板」要用的：开高低、52 周区间、成交量额、市值、估值。
# 索引同样是照着实测原文一个一个数出来的（tools/probe_quote_fields.py），
# 并且做了交叉验算：**price / EPS 必须等于 PE**，NVDA / AAPL / KO / TSLA 四只
# 全部吻合到小数点后两位 —— 这条关系是这两个位置最硬的证据。
# 另外 [12] 总市值与东财的 f116 完全一致（5,160,533,000,000 对 5,160,533,000,000），
# [30] 成交额与东财 f48 也一致（26.14B）。
# ---------------------------------------------------------------------
_Q_OPEN = 5          # 今开
_Q_HIGH = 6          # 今日最高
_Q_LOW = 7           # 今日最低
_Q_W52_HIGH = 8      # 52 周最高
_Q_W52_LOW = 9       # 52 周最低
_Q_VOLUME = 10       # 成交量（股）
_Q_AVG_VOL10 = 11    # 10 日均量（实测：AAPL 36.0M / KO 16.1M，与 Nasdaq 的
                     # AverageVolume 不同口径 —— 后者是 3 个月均量，别混用）
_Q_MKTCAP = 12       # 总市值（美元）
_Q_EPS = 13          # 每股收益（TTM）
_Q_PE = 14           # 市盈率（TTM）
_Q_SHARES = 19       # 总股本
_Q_AMOUNT = 30       # 成交额（美元）
_Q_VWAP = 31         # 当日均价（成交额 / 成交量）

_PCT_TOL = 0.06      # 涨跌幅自洽容忍度（百分点）
_AMT_TOL = 0.03      # 涨跌额自洽容忍度（美元）
_ANCHOR_TOL = 0.005  # 报价与自家日 K 锚点的最大偏离（0.5%）


def _fnum(fields: list[str], idx: int) -> float | None:
    """按位置取浮点数；越界、空、`--`、`0.00` 占位一律返回 None。"""
    try:
        v = (fields[idx] or "").strip()
    except IndexError:
        return None
    if not v or v == "--":
        return None
    try:
        val = float(v)
    except ValueError:
        return None
    return val or None          # 0.0 是占位，当没有


def _fstr(fields: list[str], idx: int) -> str:
    try:
        return (fields[idx] or "").strip()
    except IndexError:
        return ""


_EXT_TIME_RE = re.compile(
    r"^[A-Z][a-z]{2} \d{1,2} (\d{1,2}):(\d{2})(AM|PM) [A-Z]{2,4}$"
)


def _looks_like_time(s: str) -> bool:
    """新浪的时间长这样：`Oct 15 07:59PM EDT`。

    为什么要专门判一下：万一位串了，就会把一坨数字（甚至 `0.00`）当成
    延长时段价显示出去。要求「时间字段真的是个时间」能挡掉绝大部分错位。
    """
    return bool(_EXT_TIME_RE.match(s or ""))


def _ext_session(when: str) -> str | None:
    """
    从延长时段时刻本身的 AM / PM 判断这一段是盘前还是盘后。

    为什么不看「现在是几点」而看**报价自己的时刻**：接口拿到的可能是一段
    已经过去的行情（比如夜里 23:00 取到的仍是当日 19:59 的盘后价）。
    用报价自己的时刻判定，标签永远和数字对得上；用当前时间判定，
    深夜就会把 19:59 的盘后价标成「盘前」。

    盘前 04:00–09:30、盘后 16:00–20:00 都是美东，AM 只会出现在盘前那一段，
    所以「AM → 盘前」是成立的。12:xxAM 这种午夜时刻实际不会出现，
    出现了也不会命中这两段（`_ext_block` 的基准校验会把它挡掉）。
    """
    m = _EXT_TIME_RE.match(when or "")
    if not m:
        return None
    return "pre" if m.group(3) == "AM" else "post"


def _ext_block(
    session: str,
    price: float | None,
    pct: float | None,
    amt: float | None,
    when: str,
    base: float | None,
    volume: float | None = None,
) -> dict | None:
    """
    校验并组装延长时段报价块；不自洽就返回 None（宁可不显示）。

    自洽验算是这里的关键防线：位置错一位时，「价 / 涨跌幅 / 涨跌额」三者
    几乎不可能同时和基准价算得通。它挡的是「数字看着正常但是错位」这种
    最难发现的问题。

    `base` 必须传 `[1] last`（最近一次常规收盘）。这一点踩过坑：
    曾经以为盘前该拿 `[26] preclose` 当基准，结果盘前价一直整块被丢弃，
    页面只好退回显示上一交易日的收盘价 —— 用户看到的就是「价格不动」。
    实测证据见本区段开头第 3 条。
    """
    if not price or price <= 0:
        return None
    if base and pct is not None:
        if abs((price - base) / base * 100 - pct) > _PCT_TOL:
            return None
    if base and amt is not None:
        if abs((price - base) - amt) > _AMT_TOL:
            return None
    return {
        "session": session,
        "price": round(price, 4),
        "change_pct": pct,
        "change": amt,
        "base": round(base, 4) if base else None,
        "time": when,
        "volume": volume,
    }


def _parse_sina_quote(body: str) -> dict | None:
    """把 `var hq_str_gb_xxx="a,b,c,..."` 解成结构化报价。"""
    if '"' not in body:
        return None
    fields = body.split('"')[1].split(",")

    last = _fnum(fields, _Q_LAST)
    if not last:
        return None
    preclose = _fnum(fields, _Q_PRECLOSE)
    amt = _fnum(fields, _Q_LAST_AMT)
    pct = _fnum(fields, _Q_LAST_PCT)

    # 常规时段这三者必须先自洽，否则说明字段位置串了，整块都不要
    if preclose and amt is not None:
        if abs((last - preclose) - amt) > _AMT_TOL:
            return None
        if pct is not None and abs((last - preclose) / preclose * 100 - pct) > _PCT_TOL:
            return None

    out = {
        "last": round(last, 4),
        "change_pct": pct,
        "change": amt,
        "preclose": round(preclose, 4) if preclose else None,
        "quote_time": _fstr(fields, _Q_QUOTE_TIME),
        "close_time": _fstr(fields, _Q_CLOSE_TIME),
        "pre": None,
        "post": None,
    }

    # 延长时段（盘前 **和** 盘后）只有一个块，靠 [24] 的 AM / PM 分是哪一段。
    # 基准统一是 last（最近一次常规收盘），**不是** preclose：
    #   · 盘前 09:00，last = 昨日收盘 → 盘前涨跌幅就是相对昨日收盘，对
    #   · 盘后 17:00，last = 今日收盘 → 盘后涨跌幅就是相对今日收盘，也对
    # 所以一个基准两段通用。用 preclose 会在盘前算出 -1.44%（实测），
    # 自洽验算直接不过，整块被丢。
    ext_time = _fstr(fields, _Q_EXT_TIME)
    session = _ext_session(ext_time)
    if session:
        block = _ext_block(
            session,
            _fnum(fields, _Q_EXT),
            _fnum(fields, _Q_EXT_PCT),
            _fnum(fields, _Q_EXT_AMT),
            ext_time,
            last,
            _fnum(fields, _Q_EXT_VOL),
        )
        # 只在属于它的那个键上出现：盘前就填 pre、盘后就填 post。
        # 这样 `_pick_session()` 的「当前该看哪一段」与「哪一段真有数据」
        # 天然一致，不会出现「盘前显示昨日收盘」这种回退。
        if block:
            out[block["session"]] = block

    # 「行情面板」那一格要的字段。全都不参与上面那套自洽验算 ——
    # 它们是**附加信息**，取不到就是取不到（None），不该因为缺一个市值
    # 就把整份报价丢掉；也不该拿 0 冒充「市值 0 元」。
    stats = {
        "open": _fnum(fields, _Q_OPEN),
        "high": _fnum(fields, _Q_HIGH),
        "low": _fnum(fields, _Q_LOW),
        "prev_close": round(preclose, 4) if preclose else None,
        "week52_high": _fnum(fields, _Q_W52_HIGH),
        "week52_low": _fnum(fields, _Q_W52_LOW),
        "volume": _fnum(fields, _Q_VOLUME),
        "amount": _fnum(fields, _Q_AMOUNT),
        "market_cap": _fnum(fields, _Q_MKTCAP),
        "pe": _fnum(fields, _Q_PE),
        "eps": _fnum(fields, _Q_EPS),
        "avg_volume10": _fnum(fields, _Q_AVG_VOL10),
        "shares": _fnum(fields, _Q_SHARES),
        "vwap": _fnum(fields, _Q_VWAP),
    }
    # 过滤掉 0 / None：`[15..18]` 那种恒为 0 的死字段，混进来会让用户
    # 看到「总市值 0」这种既不真也不假的数字。
    out["stats"] = {k: v for k, v in stats.items() if v}
    out["stats_source"] = "sina"

    return out


def _sina_quote_raw(ticker: str) -> dict | None:
    """抓新浪美股报价原文。用代码变体逐个试，绕开 BRK.B / BRK-B 的格式坑。"""
    for sym in symbol_variants(ticker):
        try:
            r = http.get(
                f"https://hq.sinajs.cn/list=gb_{sym.lower()}",
                referer="https://finance.sina.com.cn",   # 不带这个会被拒
                timeout=12,
                encoding="gbk",
            )
            parsed = _parse_sina_quote(r.text)
        except Exception:
            continue
        if parsed:
            return parsed
    return None


def _anchor_ok(quote: dict, anchor_close: float | None) -> tuple[bool, str]:
    """
    用**自家日 K 的收盘价**给报价做身份校验。

    为什么必须要这一步：新浪这个接口的符号映射偶有错配（`gb_evo` 的名字就是
    别的标的）。只信它自己的数字，就等于把「报价对不对」这件事交给同一个来源
    自己担保。拿日 K 锚一下是跨来源的独立验证。

    锚点判定故意宽松地接受两种情形 —— 因为「日 K 最后一根」到底等于报价里的
    `last` 还是 `preclose`，取决于当前处在盘前 / 盘中 / 收盘后哪一段：

      · 当日 K 线已写入 → 日 K 最后一根 = 当日收盘 = 报价的 `last`
      · 当日 K 线还没写入（盘前、或盘中）→ 日 K 最后一根 = 昨收 = 报价的 `preclose`
    """
    if not anchor_close or anchor_close <= 0:
        return False, "没有可用的日 K 收盘价做锚点"

    cands = {"最新价": quote.get("last"), "昨收": quote.get("preclose")}
    for name, val in cands.items():
        if val and abs(val - anchor_close) / anchor_close <= _ANCHOR_TOL:
            return True, f"与日 K 收盘价 {anchor_close} 一致（{name}）"
    detail = "、".join(f"{k}={v}" for k, v in cands.items() if v)
    return False, f"报价（{detail}）与日 K 收盘价 {anchor_close} 对不上"


def pick_showing(q: dict) -> dict:
    """
    从一份报价里挑出「当前该摆到最显眼位置的那一段」，并给好标签与时间戳。

    这个函数存在的原因是**同一段逻辑被三个地方需要**：`/api/quote`、
    实时推送的每一个 tick、以及工具层的 `get_quote`。三处各写一遍的结果是
    「盘前 09:20 时页面说盘前、客服说收盘」这种自相矛盾 —— 而这类矛盾
    恰恰是最容易让用户怀疑数据的。所以口径只留一份。

    返回的块里 `session` 是 pre / post / regular，`label` 是给人看的
    （盘前 / 盘后 / 交易中 / 收盘）。

    `session` 没传就自己推。这一点踩过坑：实时推送那条路拿到的是
    `parse_sina_batch()` 出来的**原始报价**，里面只有 `pre` / `post` 两个块，
    **没有** `session` 键。当时这里默认成 `"regular"`，于是盘前时段
    推给页面的每一个 tick 都是昨收价 —— 数字不变、标签写着「收盘」，
    正好复现了用户最初投诉的那个现象。既然「该看哪一段」的口径只该有一份，
    默认值就不该是一个可能错的常量，而应该是**当场算出来**。
    """
    session = q.get("session") or _pick_session(q)
    block = q.get("post") if session == "post" else (q.get("pre") if session == "pre" else None)
    state = market_clock.market_state().get("state")

    if block:
        out = dict(block)
    else:
        out = {
            "session": "regular",
            "price": q.get("last"),
            "change_pct": q.get("change_pct"),
            "change": q.get("change"),
            "base": q.get("preclose"),
            # 盘中 `last` 是**实时价**，配对的时间戳得用行情时刻（北京）而不是
            # 上次收盘时刻 —— 否则页面会写着「截至 昨天 04:00PM」，而数字在动。
            "time": q.get("quote_time") if state == "open" else q.get("close_time"),
            "time_zone": "北京" if state == "open" else "",
        }

    if (out.get("session") or "regular") == "regular":
        # 盘中标的看的是实时价，叫「收盘」会和数字本身矛盾；只有真的休市了才叫「收盘」。
        out["label"] = "交易中" if state == "open" else "收盘"
    else:
        out["label"] = {"pre": "盘前", "post": "盘后"}.get(out.get("session"), "收盘")
    return out


# ---- 批量报价：实时推送的前提 -------------------------------------------------
#
# 新浪这个接口支持 `list=gb_nvda,gb_aapl,...`，一次拿多只。实测 3 只一次请求
# 687ms（走代理），和单只差不多 —— 也就是说「N 只票各自每秒一问」可以压成
# 「每秒一问」，请求量不随关注数增长。这是敢做秒级推送的前提，
# 否则开三个标签页就是三倍压力，源站迟早给脸色。

_SINA_LINE = re.compile(r'var hq_str_gb_([a-z0-9._\-]+)="(.*?)"', re.S)


def parse_sina_batch(text: str) -> dict[str, dict]:
    """把批量返回的多行原文解成 `{代码: 报价}`。单只的解析逻辑完全复用。"""
    out: dict[str, dict] = {}
    for m in _SINA_LINE.finditer(text or ""):
        sym, body = m.group(1).upper(), m.group(2)
        parsed = _parse_sina_quote('"' + body + '"')
        if parsed:
            out[sym] = parsed
    return out


def fetch_sina_batch(tickers: list[str]) -> tuple[dict[str, dict], list[str]]:
    """
    一次请求取多只报价。返回 `({代码: 报价}, 失败的代码列表)`。

    失败的（含 BRK.B 这类带点的代码）由调用方按变体逐个重试 —— 批量图快，
    逐只重试图全，两者不冲突。
    """
    syms = [t.strip().upper() for t in tickers if t and t.strip()]
    if not syms:
        return {}, []

    url = "https://hq.sinajs.cn/list=" + ",".join(f"gb_{s.lower()}" for s in syms)
    try:
        # 这条路径每秒跑一次，重试交给外层（QuoteFeed 下一轮会自然重来），
        # 内层重试只会让一轮的耗时变得不可预测。
        r = http.get(url, referer="https://finance.sina.com.cn", timeout=10, encoding="gbk")
        got = parse_sina_batch(r.text)
    except Exception:
        return {}, syms

    # 返回的变量名是小写代码，和请求时的大小写对不上，所以按小写建索引再回填
    by_lower = {k.lower(): v for k, v in got.items()}
    out: dict[str, dict] = {}
    missing: list[str] = []
    for s in syms:
        hit = by_lower.get(s.lower())
        if hit:
            out[s] = hit
        else:
            missing.append(s)
    return out, missing


# ---- 腾讯报价：批量兜底 + 中文名来源 -------------------------------------------
#
# 腾讯 `qt.gtimg.cn/q=usNVDA,usAAPL` 有两个新浪给不了的东西：
#   1. **中文名**在字段 [1]（"英伟达"），新浪的报价里没有中文名；
#   2. 批量里带点的类别股照样认（`usBRK.B` 有 391 行数据），而新浪批量里
#      `gb_brk.b` 拿不到 —— 这就是上一轮 `fetch_sina_batch` 里那个 missing 的由来。
# 所以它在这里的角色是「新浪批量没回来的那些」的一次性兜底：
# 原本要逐只补 3 个请求，现在压成 1 个。
#
# 字段仍按位置取值（和所有免费接口一样），但**同样做自洽验算** ——
# 「价 / 涨跌额 / 涨跌幅」三者必须和昨收算得通，否则整块丢掉。
# 这条防线挡的是「位置错一位」这种最难肉眼发现的问题。
#
# 注意：腾讯**没有**美股的盘前盘后（实测 `usNVDA_pm` 与 `usNVDA.OQ` 都返回
# `pv_none_match`）。所以延长时段仍然只能靠新浪，这里只做常规时段。

_T_Q = {
    "name": 1, "code": 2, "last": 3, "preclose": 4, "open": 5, "volume": 6,
    "time": 30, "change": 31, "pct": 32, "high": 33, "low": 34,
    "currency": 35, "turnover": 37, "turnover_rate": 38, "pe": 39,
    "float_cap": 44, "mktcap": 45,
    "name_en": 46, "eps": 47, "w52_high": 48, "w52_low": 49,
    "pb": 51, "dividend_yield": 52, "shares": 62, "float_shares": 63,
}

# 上面 `turnover_rate / pb / dividend_yield / eps / mktcap` 这几格是**反查出来的**，
# 不是文档里的。反查办法：拿 4 只口径已知的股票做交叉验算，全部对得上才敢用。
#
#   · `pe = last / eps` 在 AAPL(343.46/8.72=39.39) / NVDA(214.13/7.91=27.07)
#     / KO(93.90/3.33=28.20) / XOM(178.98/7.77=23.03) 四只上精确吻合
#     → [39] 是市盈率、[47] 是每股收益，这一对不会错。
#   · `dividend_yield` 与公开口径对得上：AAPL 0.31 / MSFT 0.70 / T 4.74 /
#     MO 5.71 / JNJ 2.08 / PG 2.71 / KO 2.24 / XOM 2.30（都是 %）
#   · `pb` 的特征很硬：MO 是 **-47.01**（它的净资产为负，市盈率不可能为负、
#     市净率才会），AAPL 46.62 / KO 11.18 / BRK.B 1.52 也都符合常识
#   · `turnover_rate` （换手率）：KO 23.08M / 4.27B = 0.54% ✓
#
# 注意 [44] 是**流通市值**、[45] 才是**总市值**（NVDA 4.97T / 5.17T）。
# `mktcap` 取总市值（和行情软件默认口径一致），流通市值另存 `float_cap`。
#
# 还有一个必须记住的坑：腾讯的 EPS 与新浪的 EPS **不是同一个口径**
# （NVDA 腾讯 7.91 / 新浪 6.57，PE 一个 27 一个 32），所以两家的 PE
# 绝不能混着用 —— 面板主字段一律以新浪为准，腾讯只补新浪没有的那几格。

# 腾讯代码后缀 → 交易所。`NVDA.OQ`、`BRK.B.N`
_T_SUFFIX = {"OQ": "NASDAQ", "N": "NYSE", "AM": "AMEX", "AMEX": "AMEX"}

_TENCENT_LINE = re.compile(r'v_(us[a-zA-Z0-9._\-]+)="([^"]*)"')


def _tfnum(fields: list[str], idx: int) -> float | None:
    """按位置取浮点数。与新浪的 `_fnum` 不同：**保留 0**。

    腾讯把很多没用到的字段填 `0`，所以「0 当占位」的规则在这里会把
    合法的「涨跌额 = 0」也误判掉。
    """
    try:
        v = (fields[idx] or "").strip()
    except IndexError:
        return None
    if not v or v == "--":
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _tstr(fields: list[str], idx: int) -> str:
    try:
        return (fields[idx] or "").strip()
    except IndexError:
        return ""


def _parse_tencent_quote(body: str, symbol: str) -> dict | None:
    """把 `200~英伟达~NVDA.OQ~217.23~...` 解成和 `_parse_sina_quote` 同形状的报价。"""
    fields = (body or "").split("~")
    if len(fields) < 35:                 # 太短说明不是报价，位置一定不可信
        return None

    last = _tfnum(fields, _T_Q["last"])
    if not last or last <= 0:
        return None
    preclose = _tfnum(fields, _T_Q["preclose"])
    change = _tfnum(fields, _T_Q["change"])
    pct = _tfnum(fields, _T_Q["pct"])

    # 自洽验算：和昨收对不上就整块不要
    if preclose and change is not None:
        if abs((last - preclose) - change) > _AMT_TOL:
            return None
        if pct is not None and abs((last - preclose) / preclose * 100 - pct) > _PCT_TOL:
            return None

    code = _tstr(fields, _T_Q["code"])
    suffix = code.rsplit(".", 1)[-1].upper() if "." in code else ""
    when = _tstr(fields, _T_Q["time"])

    return {
        # —— 与新浪报价同名的字段，好让 pick_showing / _anchor_ok 直接复用
        "last": round(last, 4),
        "change_pct": pct,
        "change": change,
        "preclose": round(preclose, 4) if preclose else None,
        "quote_time": when,
        "close_time": when,
        "pre": None,          # 腾讯没有延长时段
        "post": None,
        # —— 腾讯独有的补充信息
        "name": _tstr(fields, _T_Q["name"]),
        "name_en": _tstr(fields, _T_Q["name_en"]),
        "code": code,
        "symbol": symbol,
        "market": _T_SUFFIX.get(suffix, ""),
        "open": _tfnum(fields, _T_Q["open"]),
        "high": _tfnum(fields, _T_Q["high"]),
        "low": _tfnum(fields, _T_Q["low"]),
        "volume": _tfnum(fields, _T_Q["volume"]),
        "turnover": _tfnum(fields, _T_Q["turnover"]),          # 成交额（美元）
        "turnover_rate": _tfnum(fields, _T_Q["turnover_rate"]),  # 换手率（%）
        "mktcap": _tfnum(fields, _T_Q["mktcap"]),      # 总市值，单位：亿（美元）
        "float_cap": _tfnum(fields, _T_Q["float_cap"]),  # 流通市值，单位：亿
        "pe": _tfnum(fields, _T_Q["pe"]),
        "eps": _tfnum(fields, _T_Q["eps"]),
        "pb": _tfnum(fields, _T_Q["pb"]),
        "dividend_yield": _tfnum(fields, _T_Q["dividend_yield"]),
        "shares": _tfnum(fields, _T_Q["shares"]),          # 总股本（股）
        "currency": _tstr(fields, _T_Q["currency"]),
        "w52_high": _tfnum(fields, _T_Q["w52_high"]),
        "w52_low": _tfnum(fields, _T_Q["w52_low"]),
        "source": "tencent",
    }


def parse_tencent_batch(text: str) -> dict[str, dict]:
    """把 `v_usNVDA="..."; v_usAAPL="...";` 解成 `{代码: 报价}`。"""
    out: dict[str, dict] = {}
    for m in _TENCENT_LINE.finditer(text or ""):
        sym = m.group(1)[2:].upper()          # 去掉 us 前缀
        parsed = _parse_tencent_quote(m.group(2), sym)
        if parsed:
            out[sym] = parsed
    return out


def fetch_tencent_batch(tickers: list[str]) -> tuple[dict[str, dict], list[str]]:
    """一次请求取多只腾讯报价。返回 `({代码: 报价}, 失败的代码列表)`。"""
    syms = [t.strip().upper() for t in tickers if t and t.strip()]
    if not syms:
        return {}, []

    url = "https://qt.gtimg.cn/q=" + ",".join(f"us{s}" for s in syms)
    try:
        r = http.get(url, referer="https://gu.qq.com/", timeout=10, encoding="gbk")
        got = parse_tencent_batch(r.text)
    except Exception:
        return {}, syms

    out: dict[str, dict] = {}
    missing: list[str] = []
    for s in syms:
        hit = got.get(s) or got.get(s.replace("-", "."))
        if hit:
            out[s] = hit
        else:
            missing.append(s)
    return out, missing


# 中文名的小缓存：新闻层要频繁用到，但它几乎不变，没必要每次问源站
_CN_NAME_CACHE: dict[str, tuple[float, str]] = {}
_CN_NAME_TTL = 6 * 3600


def cn_name(ticker: str) -> str:
    """
    取标的的中文名（"英伟达"）。

    用途是**新闻检索**：新浪那条中文美股流里写的都是"英伟达"而不是"NVDA"，
    拿代码去过滤等于什么都搜不到。
    """
    t = (ticker or "").upper().strip()
    if not t:
        return ""
    hit = _CN_NAME_CACHE.get(t)
    if hit and time.time() - hit[0] < _CN_NAME_TTL:
        return hit[1]
    got, _ = fetch_tencent_batch([t])
    name = (got.get(t) or {}).get("name") or ""
    if name:
        _CN_NAME_CACHE[t] = (time.time(), name)
    return name


# ---- 服务端定时推送要用的内部取数（薄封装，便于测试替换） ----------------------

def stream_anchor(ticker: str) -> float | None:
    """实时推送用的锚点：日 K 最后一根的收盘价。取不到返回 None。"""
    try:
        df = get_price_history(ticker, period="1y")
    except Exception:
        return None
    return float(df["close"].iloc[-1]) if not df.empty else None


def _degraded_note(why: str, degraded: str) -> str:
    """在锚点结论后面补一句「这份报价少了什么」，供页面直接显示。"""
    if degraded == "tencent-no-extended":
        return (why + "；该报价来自腾讯，**不含**盘前/盘后（腾讯没有美股的延长时段"
                       "数据），所以此刻看到的是最近一次常规收盘价。")
    return why


def get_extended_quote(ticker: str, anchor_close: float | None = None,
                       use_cache: bool = True) -> dict:
    """
    取「常规收盘 + 盘前 / 盘后」这一整块报价。

    返回字段：
      last / change_pct / change / preclose / quote_time / close_time
      pre   / post      延长时段报价块（**二选一**，没数据时为 None）
      session           当前该看哪一个：pre / regular / post（由交易时段决定）
      source            数据源名
      verified          有没有通过独立锚点校验
      note              校验结论（给页面直接显示）
      fetched_at / cache_age

    注意 `pre` 和 `post` 是**互斥**的：新浪把盘前和盘后放在同一个字段块里
    （`[21..27]`），靠 `[24]` 的 AM / PM 区分，所以同一时刻只可能有一个有值。

    `anchor_close` 传自家日 K 最后一根的收盘价（`/api/price` 里顺手就有）。
    锚不上就 `verified=False`，页面据此不展示 —— 宁可少显示一个数字，
    也不能把来路可疑的价格摆在用户面前。
    """
    ticker = (ticker or "").upper()
    ttl = price_cache_ttl()

    if use_cache:
        with _EXT_LOCK:
            hit = _EXT_CACHE.get(ticker)
        if hit and time.time() - hit[0] < ttl:
            cached = dict(hit[1])
            cached["cache_age"] = round(time.time() - hit[0], 1)
            # 锚点是请求方给的，可能每次不同，所以校验每次都重做一遍
            ok, why = _anchor_ok(cached, anchor_close)
            cached["verified"] = ok
            cached["note"] = _degraded_note(why, cached.get("degraded") or "")
            cached["session"] = _pick_session(cached)
            return cached

    raw = _sina_quote_raw(ticker)
    degraded = ""
    if not raw:
        # 新浪没给 → 用腾讯的**常规时段**报价顶上，并如实说明「这一段没有延长时段」。
        # 为什么不直接报错：整体报错会让页面顶部的价格整块消失。
        # 而给出一个「没有盘前盘后的常规价」，比什么都不给有用得多 ——
        # 前提是**必须说明**，否则用户会以为盘前真的没动。
        tq, _ = fetch_tencent_batch([ticker])
        raw = tq.get(ticker)
        if raw:
            raw = dict(raw)
            degraded = "tencent-no-extended"

    if not raw:
        return {
            "error": "没有取到盘前/盘后报价",
            "source": "sina", "verified": False,
            "note": "新浪与腾讯的报价接口都没返回可解析的数据",
            "fetched_at": time.time(),
        }

    raw["source"] = raw.get("source") or "sina"
    raw["degraded"] = degraded
    raw["fetched_at"] = time.time()
    with _EXT_LOCK:
        _EXT_CACHE[ticker] = (raw["fetched_at"], dict(raw))

    ok, why = _anchor_ok(raw, anchor_close)
    out = dict(raw)
    out["verified"] = ok
    out["note"] = _degraded_note(why, degraded)
    out["session"] = _pick_session(out)
    out["cache_age"] = 0.0
    return out


def _pick_session(q: dict) -> str:
    """
    当前该展示哪一段的价格：pre / regular / post。

    优先级看**交易时段**，而不是「哪个块有数据」—— 收盘后盘后块的数字会一直
    留着，如果只按「有数据」判断，第二天盘前就会把昨天的盘后价当成盘前价。

    但时段只是第一层；第二层必须确认「那一段真的有数据」：
    `[21..27]` 只有一个块，盘前那一刻它装的是盘前价、其余时刻装的是别的
    （当日盘后价，或者什么都没来得及更新）。两个条件都满足才展示延长时段，
    否则退回 regular。**这个「否则」正是上一轮的 bug 所在**：
    当时 `q["pre"]` 永远是 None（[15..18] 恒为 0.00），于是每问必退回
    regular，盘前时段页面上写死的是上一交易日的收盘价。
    """
    state = market_clock.market_state().get("state")
    if state == "pre":
        return "pre" if q.get("pre") else "regular"
    if state in ("post", "closed", "weekend"):
        return "post" if q.get("post") else "regular"
    return "regular"


# =====================================================================
# 四、股票搜索与排行榜
#
# 两个数据源，都是免费公开接口，国内直连可访问：
#   1. 搜索   —— 东财 suggest（带交易所字段，最全）/ 新浪 suggest（兜底）
#   2. 排行   —— 东财 clist（服务端支持市场过滤）/ 新浪 getList（翻页兜底）
#
# 两个源字段名不同，这里统一成同一份结构，前端只认一套字段：
#   ticker / name / cn_name / exchange / market / price / change_pct
#   volume / turnover / mktcap / pe / category / type
# =====================================================================

# 东财公开的 suggest token，可在环境变量里覆盖
_EM_TOKEN = os.environ.get(
    "FILINGLENS_EM_TOKEN", "D43BF722C8E33BDC906FB84D85E326E8"
)

# 东财市场编号 → 交易所名
_MKT_NAME = {"105": "NASDAQ", "106": "NYSE", "107": "AMEX"}

# 搜索建议的超时：**这个接口是给「打字时的下拉框」用的，不是给页面加载用的。**
# 原来沿用通用的 8 秒 + 1 次重试，最坏要 16 秒 —— 实测冷启动时搜「闪迪」
# 整整等了 10 秒才出结果，用户的原话是「等半天才刷新」。
# 三个源是并发的，任何一个慢都不该拖住另外两个：宁可少一个源，也不能让下拉框卡住。
_SUGGEST_TIMEOUT = 3.5

# 东财 TypeUS → 证券类型（1 普通股，5 ETF/ETN，其余归为「其他」）
_EM_TYPE = {"1": "股票", "5": "ETF"}

# 排行榜可用的排序维度（对外只暴露这几个键）
# 默认用成交额而不是成交量：按「成交股数」排，前排永远是几毛钱的仙股
# （拆股后股数动辄上亿），真正的龙头反而进不来，用户会觉得"这榜有问题"。
RANK_SORTS = {
    "turnover": "成交额",
    "volume": "成交量",
    "mktcap": "市值",
    "chg": "涨跌幅",
}

# 东财 fid 与新浪 sort 的取值
_EM_FID = {"volume": "f5", "turnover": "f6", "mktcap": "f20", "chg": "f3"}
_EM_FS = {"NASDAQ": "105", "NYSE": "106", "AMEX": "107"}
# 新浪没有成交额这一列，取数时先用市值排序捞一批大票，
# 再在本地按「成交量 × 价格」这个估算值重排 —— 大市值股票的成交额
# 本来也就是最大的，所以候选集够用。
_SINA_SORT = {"volume": "volume", "mktcap": "mktcap", "chg": "chg", "turnover": "mktcap"}

_RANK_MARKETS = {"", "NASDAQ", "NYSE", "AMEX"}


def _to_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# 基金类名称里通常带这些字样，用来把 ETF 从个股里分出来
_ETF_HINT = ("ETF", "ETN", "基金", "指数", "做多", "做空", "做空", "杠杆", "债券", "信托")


def _guess_type(name: str, fallback: str = "股票") -> str:
    """部分数据源不给证券类型，只能靠名字猜。"""
    if not name:
        return fallback
    upper = name.upper()
    return "ETF" if any(h in upper for h in _ETF_HINT) else fallback


def _em_suggest(keyword: str, limit: int = 10) -> list[dict]:
    """东财搜索建议：带 JYS（交易所）和 TypeUS（证券类型），信息最全。"""
    r = http.get(
        "https://searchadapter.eastmoney.com/api/suggest/get",
        params={"input": keyword, "type": "14", "token": _EM_TOKEN, "count": max(limit, 1)},
        referer="https://quote.eastmoney.com/",
        timeout=_SUGGEST_TIMEOUT,
        retries=0,
    )
    r.raise_for_status()
    data = ((r.json() or {}).get("QuotationCodeTable") or {}).get("Data") or []

    out: list[dict] = []
    for it in data:
        # 只要美股，德股/英股之类一律不要
        if str(it.get("Classify") or "") != "UsStock":
            continue
        code = str(it.get("Code") or "").strip()
        if not code:
            continue
        mkt_num = str(it.get("MktNum") or "")
        out.append(
            {
                "ticker": code.replace("_", "."),
                "name": str(it.get("Name") or ""),
                "cn_name": str(it.get("Name") or ""),
                "exchange": _MKT_NAME.get(mkt_num, str(it.get("JYS") or "")),
                "market": _MKT_NAME.get(mkt_num, ""),
                "type": _EM_TYPE.get(str(it.get("TypeUS") or ""), "其他"),
                "source": "eastmoney",
            }
        )
        if len(out) >= limit:
            break
    return out


def _sina_suggest(keyword: str, limit: int = 10) -> list[dict]:
    """
    新浪搜索建议（GBK）。

    返回形如 var suggestvalue="NVDA,41,nvda,nvda,英伟达,,英伟达,99,1,ESG,,;..."
    每条按 , 分段：名称 / 类型 / 拼音小写 / 拼音 / 中文名 / …，第 3 位才是真正的代码。
    """
    r = http.get(
        "https://suggest3.sinajs.cn/suggest/",
        params={"type": "41", "key": keyword},
        referer="https://finance.sina.com.cn/",
        timeout=_SUGGEST_TIMEOUT,
        retries=0,
    )
    r.raise_for_status()
    try:
        text = r.content.decode("gbk", errors="replace")
    except Exception:
        text = r.text

    inner = text[text.find('"') + 1 : text.rfind('"')]
    out: list[dict] = []
    for entry in inner.split(";"):
        f = entry.split(",")
        if len(f) < 5:
            continue
        ticker = (f[2] or "").strip().upper()
        if not ticker or not ticker.isascii():
            continue
        name = (f[4] or f[0] or "").strip() or ticker
        # 新浪不返回证券类型，只能从名字里认：含 ETF/ETN/基金 的都归为 ETF
        sec_type = _guess_type(name)
        out.append(
            {
                "ticker": ticker,
                "name": name,
                "cn_name": name,
                "exchange": "",
                "market": "",
                "type": sec_type,
                "source": "sina",
            }
        )
        if len(out) >= limit:
            break
    return out


def _unescape_js(s: str) -> str:
    """解 JS 字符串字面量里的 `\\uXXXX`。

    腾讯 smartbox 在部分请求下会把中文转义成 `\\u82f9\\u679c` 再返回
    （同一接口换个 header 就返回原样中文），所以两种形态都得接得住。
    """
    if "\\u" not in (s or ""):
        return s or ""
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)


_CJK = re.compile(r"[\u4e00-\u9fff]")

# smartbox 的代码后缀 → 交易所
_SB_SUFFIX = {"oq": "NASDAQ", "n": "NYSE", "am": "AMEX", "ps": "OTC", "pk": "OTC"}


def _tencent_suggest(keyword: str, limit: int = 10) -> list[dict]:
    """
    腾讯 smartbox 搜索建议。

    为什么要专门加这一路：东财和新浪**都会漏掉英文公司名**。
    实测输 `nvidia`，东财只回三只杠杆 ETF（NVDQ「二倍做空英伟达ETF」…），
    新浪回空列表，正股 NVDA **根本不在结果里** —— 排序再怎么调都救不了。
    腾讯这个接口回的是 `us~nvda.oq~Nvidia~nvidia~GP`，正股排第一。

    返回格式：`v_hint="us~代码.市场~名称~拼音~类型^下一条^…"`
    两个附带好处：**拼音**也能搜（`pinguo`），中文名直接给（`苹果`）。
    """
    r = http.get(
        "https://smartbox.gtimg.cn/s3/",
        params={"q": keyword, "t": "us"},          # t=us 限定美股，免得混进港股 A 股
        referer="https://gu.qq.com/",
        timeout=_SUGGEST_TIMEOUT,
        retries=0,
    )
    try:
        text = r.content.decode("gbk", errors="replace")
    except Exception:
        text = r.text

    m = re.search(r'v_hint="(.*?)"', text, re.S)
    if not m:
        return []
    body = m.group(1).strip()
    if not body or body == "N":
        return []

    out: list[dict] = []
    for entry in body.split("^"):
        f = entry.split("~")
        if len(f) < 5:
            continue
        market, code = f[0].strip().lower(), f[1].strip()
        if market != "us" or not code:
            continue
        parts = code.split(".")
        sym = parts[0].upper()
        suffix = parts[-1].lower() if len(parts) > 1 else ""
        if not sym:
            continue
        name = _unescape_js(f[2].strip()) or sym
        out.append({
            "ticker": sym,
            "name": name,
            "cn_name": name if _CJK.search(name) else "",
            "exchange": _SB_SUFFIX.get(suffix, ""),
            "market": _SB_SUFFIX.get(suffix, ""),
            "type": _guess_type(name),
            "source": "tencent",
        })
        if len(out) >= limit:
            break
    return out


# 搜索重排用的「衍生品」词表。
# 源站的模糊匹配会把杠杆 ETF / 期权收益 ETF / 存托凭证排到正股前面，
# 例如搜 `苹果` 时 AAPL 后面紧跟着「苹果期权收益ETFKurv」。这些对用户要做的
# 事（看这只公司的财报变化）是噪声，所以压到后面去。
_DERIVATIVE = re.compile(
    r"做空|做多|看涨|看跌|2倍|两倍|三倍|3倍|杠杆|反向|期权收益|收益策略|"
    r"\bETF\b|\bETN\b|\bNotes\b|\bWarrant|Autocallable|\bPfd\b|Preferred|"
    r"\bDep\b|dep shs|信托|基金",
    re.I,
)


def _is_alias_ticker(t: str, siblings: set[str] | None) -> bool:
    """
    判断 t 是不是「别名伪代码」。

    实测：搜 `berkshire` 时腾讯 smartbox 给出 `BRK`，而 `qt.gtimg.cn/q=usBRK`
    什么都不返回 —— 真正可交易的是 `BRK.A` / `BRK.B`。这类代码点了就报错，
    所以判为别名、排到最后（不删除，万一判断错了用户还找得到）。

    判据是「结果里存在一个以它为前缀的更长代码」。这条在类别股上很稳，
    代价是理论上可能误伤（比如真的同时存在 `A` 和 `A.B` 两只票）——
    误伤只是排序靠后，不影响可用。
    """
    if not t or not siblings:
        return False
    return any(o != t and o.startswith(t + ".") for o in siblings)


def _search_score(row: dict, kw: str, siblings: set[str] | None = None) -> int:
    """
    给一条搜索结果打分，分越高越靠前。只用于排序，不做过滤。

    `siblings` 是同一批结果里的全部代码。它用来识别**别名伪代码**：
    搜 `berkshire` 时腾讯 smartbox 会给出 `BRK`，而实测
    `qt.gtimg.cn/q=usBRK` 什么都不返回（真正可交易的只有 `BRK.A` / `BRK.B`）。
    判据是「结果里存在一个以它为前缀的更长代码」—— 这在类别股上是个稳定的信号。
    不做硬过滤，只是压后：万一判断错了，用户还找得到。
    """
    t = (row.get("ticker") or "").upper()
    name = row.get("name") or ""
    cn = row.get("cn_name") or ""
    s = 0

    if t == kw:
        s += 100                                   # 直接输代码，最确定
    elif t.replace(".", "") == kw.replace(".", ""):
        s += 80

    if cn and cn.upper() == kw:
        s += 60
    if name and name.upper() == kw:
        s += 60
    if cn and kw and kw in cn.upper():
        s += 15
    if name and kw and kw in name.upper():
        s += 15

    if row.get("type") == "ETF":
        s -= 40
    if _DERIVATIVE.search(name) or _DERIVATIVE.search(cn):
        s -= 25
    if len(t) > 5:                                  # 长代码多半是权证 / 票据 / 单位
        s -= 20

    if siblings:
        if any(o != t and o.startswith(t + ".") for o in siblings):
            s -= 30                                 # 别名伪代码，压后
    return s


def search_stocks(keyword: str, limit: int = 10) -> list[dict]:
    """
    按代码或公司名（中英文、拼音都行）搜索美股。

    三个源并行都问一次再合并去重，各补各的短板：
      腾讯 smartbox —— **英文公司名**（nvidia → NVDA）与拼音，这是另外两个源都会漏的
      东财 suggest  —— 中文名匹配好，额外带交易所（NASDAQ / NYSE / AMEX）
      新浪 suggest  —— 部分英文名（berkshire → BRK.A / BRK.B）

    排序不是照搬源站顺序，而是自己打一遍分（`_search_score`）：
    完全命中代码 > 完全命中名称 > 名称包含 > 正股 > 衍生品。
    原因是源站的模糊匹配实测会把「二倍做空英伟达ETF」排在 NVDA 前面 ——
    那对用户要做的事（看这家公司的财报变化）是纯噪声。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return []

    from concurrent.futures import ThreadPoolExecutor

    def safe(fut) -> list[dict]:
        try:
            return fut.result() or []
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_ten = pool.submit(_tencent_suggest, keyword, limit)
        f_em = pool.submit(_em_suggest, keyword, limit)
        f_sina = pool.submit(_sina_suggest, keyword, limit)
        ten = safe(f_ten)
        em = safe(f_em)
        sina = safe(f_sina)

    # 合并：先到先得，但后面来的源可以**补齐前面缺的字段**（比如东财有交易所、
    # 腾讯有拼音）。这样同一只票不必因为「哪个源先回来」而信息有多有少。
    merged: list[dict] = []
    index: dict[str, dict] = {}
    for row in ten + em + sina:
        t = row.get("ticker")
        if not t:
            continue
        if t in index:
            cur = index[t]
            for k, v in row.items():
                if not cur.get(k) and v:
                    cur[k] = v
            continue
        index[t] = row
        merged.append(row)

    kw = keyword.upper()
    tickers = {r["ticker"] for r in merged}
    # 分两层：别名伪代码（点了会报错的）永远垫底；同层内按得分排，同分保持
    # 「腾讯 → 东财 → 新浪」的原始先后（Python 的 sort 是稳定的）。
    merged.sort(key=lambda r: (1 if _is_alias_ticker(r["ticker"], tickers) else 0,
                               -_search_score(r, kw)))
    return merged[:limit]


# ---------- 排行榜：东财（服务端支持市场过滤）----------


def _em_rank(sort: str, market: str, limit: int) -> list[dict]:
    fs = "m:" + _EM_FS.get(market, "105,106,107")
    r = http.get(
        "https://push2.eastmoney.com/api/qt/clist/get",
        params={
            "pn": 1,
            "pz": max(limit * 2, 40),
            "po": 1,
            "np": 1,
            "fltt": 2,
            "invt": 2,
            "fid": _EM_FID.get(sort, "f5"),
            "fs": fs,
            "fields": "f12,f14,f5,f6,f2,f3,f13,f20",
        },
        referer="https://quote.eastmoney.com/",
        timeout=8,
        retries=1,
    )
    r.raise_for_status()
    diff = ((r.json() or {}).get("data") or {}).get("diff") or []

    out: list[dict] = []
    for it in diff:
        if str(it.get("f12") or "") in ("-", ""):
            continue
        mkt_num = str(it.get("f13") or "")
        price = _to_float(it.get("f2"))
        volume = _to_float(it.get("f5"))
        if price <= 0:
            continue
        out.append(
            {
                "ticker": str(it["f12"]).replace("_", "."),
                "name": str(it.get("f14") or ""),
                "cn_name": str(it.get("f14") or ""),
                "exchange": _MKT_NAME.get(mkt_num, ""),
                "market": _MKT_NAME.get(mkt_num, ""),
                "price": price,
                "change_pct": _to_float(it.get("f3")),
                "volume": volume,
                "turnover": _to_float(it.get("f6")),
                "mktcap": _to_float(it.get("f20")),
                "type": "股票",
                "source": "eastmoney",
            }
        )
        if len(out) >= limit:
            break
    return out


# ---------- 排行榜：新浪（翻页兜底）----------


def _sina_rank_page(page: int, sort: str) -> list[dict]:
    """新浪美股列表接口固定每页 20 条，且不支持按市场筛选，只能翻页后自己过滤。"""
    try:
        r = http.get(
            "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/x=/US_CategoryService.getList",
            params={"page": page, "num": 20, "sort": sort, "asc": 0, "market": ""},
            referer="https://finance.sina.com.cn/",
            timeout=20,
            retries=1,
        )
        r.raise_for_status()
    except Exception:
        # 翻页里某一页失败不该拖垮整份榜单，交给上层拼其他页的结果
        return []

    text = r.text
    s, e = text.find("({"), text.rfind(")")
    if s < 0 or e <= s:
        return []
    import json as _json

    try:
        rows = _json.loads(text[s + 1 : e]).get("data") or []
    except Exception:
        return []

    out: list[dict] = []
    for it in rows:
        sym = str(it.get("symbol") or "").strip()
        price = _to_float(it.get("price"))
        volume = _to_float(it.get("volume"))
        mktcap = _to_float(it.get("mktcap"))
        # 只过滤掉明确无意义的行：测试代码（ZZZT*）和既没价格也没市值的空壳。
        # 注意不能拿 volume>0 当门槛 —— 非交易时段源站会把成交量返回 0，
        # 那样子一刀切会把整份榜单清空。
        if not sym or sym.startswith("ZZZT"):
            continue
        if price <= 0 and mktcap <= 0:
            continue
        mkt = str(it.get("market") or "").strip().upper()
        cats = it.get("category")
        cat = cats if isinstance(cats, str) else ""
        out.append(
            {
                "ticker": sym.replace("_", "."),
                "name": str(it.get("cname") or it.get("name") or sym),
                "cn_name": str(it.get("cname") or ""),
                "exchange": mkt,
                "market": mkt,
                "price": price,
                "change_pct": _to_float(it.get("chg")),
                "volume": volume,
                # 新浪不给成交额，用「成交量 × 最新价」估算。
                # 均价与收盘价有偏差，但用来排序足够，页面上也标注了是估算。
                "turnover": round(volume * price, 2) if (volume > 0 and price > 0) else 0.0,
                "mktcap": mktcap,
                "pe": _to_float(it.get("pe")),
                "category": cat,
                "type": _guess_type(str(it.get("cname") or it.get("name") or "")),
                "source": "sina",
            }
        )
    return out


def get_stock_ranking(
    sort: str = "turnover",
    market: str = "",
    limit: int = 20,
    kind: str = "stock",
) -> list[dict]:
    """
    美股排行榜。

    sort   —— turnover 成交额（默认）/ volume 成交量 / mktcap 市值 / chg 涨跌幅
    market —— "" 全部 / NASDAQ / NYSE / AMEX
    kind   —— stock 仅个股（剔掉 ETF）/ all 含 ETF
    """
    sort = sort if sort in RANK_SORTS else "turnover"
    market = (market or "").strip().upper()
    if market not in _RANK_MARKETS:
        market = ""
    kind = kind if kind in ("stock", "all") else "stock"

    # 1) 东财：服务端就能按市场过滤，一次请求搞定，优先
    try:
        rows = _em_rank(sort, market, limit)
        if rows:
            rows = [r for r in rows if kind == "all" or r["type"] != "ETF"]
            if rows:
                return rows[:limit]
    except Exception:
        pass

    # 2) 新浪兜底：并行翻页。接口每页只有 20 条，要过滤就得翻更多页。
    #    并发别开太大 —— 国内接口对并发连接比较敏感，容易超时。
    from concurrent.futures import ThreadPoolExecutor

    need_pages = 8 if (market or kind == "stock") else 3
    sina_sort = _SINA_SORT.get(sort, "volume")
    pages = list(range(1, need_pages + 1))
    collected: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(len(pages), 4)) as pool:
        for rows in pool.map(lambda p: _sina_rank_page(p, sina_sort), pages):
            collected.extend(rows or [])

    if market:
        collected = [r for r in collected if r["market"] == market]
    if kind == "stock":
        collected = [r for r in collected if r["type"] != "ETF"]

    key = {
        "volume": lambda r: r["volume"],
        "mktcap": lambda r: r["mktcap"],
        "chg": lambda r: r["change_pct"],
        "turnover": lambda r: r["turnover"],
    }[sort]

    # 这一列全为 0（非交易时段很常见）时排序没有意义，
    # 这时保留数据源自己的返回顺序 —— 那个顺序本身就是源站给出的榜单。
    if any(key(r) > 0 for r in collected):
        collected.sort(key=key, reverse=True)
    return collected[:limit]

