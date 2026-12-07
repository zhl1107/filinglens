# -*- coding: utf-8 -*-
"""
当日分时（1 分钟）行情。

为什么需要它
------------
实时推送解决的是「当前这一个数字在动」，而人判断「今天走成什么样」靠的是
**一条线**。日 K 在盘中是空的（源站要等收盘才写当日那根），所以分时是
盘中与延长时段唯一能看的走势图。

为什么从东财换成腾讯（这是一次被迫的换源，值得记下来）
----------------------------------------------------
原来用的是东方财富 `push2his.eastmoney.com/api/qt/stock/trends2/get`。
它在本机**完全不可达**：TCP 能连、TLS 能握手（TLSv1.3，证书也对得上），
但一发 HTTP 请求就被 RST。实测（`tools/probe_direct.py`）：

    push2his.eastmoney.com   TCP ok   TLS ok   GET → RemoteDisconnected
    push2.eastmoney.com      TCP ok   TLS ok   GET → 空
    同批次的 www.baidu.com / hq.sinajs.cn / data.sec.gov 直连全部 200

也就是说不是本机网络问题，是**这两个行情主机单独在拦我们**。
而东财的新闻主机（`search-api-web`）与快讯主机（`newsapi`）是通的 ——
同一家公司不同主机策略不同，这在真实环境里很常见。既然换不了源站的策略，
就换源。腾讯这条路实测稳：

    https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=usNVDA

返回结构：

    data.usNVDA.data.date      = "20261015"
    data.usNVDA.data.data      = ["0930 214.18 4915335",
                                  "0931 214.18 10886518", ...]      ← 391 条
    data.usNVDA.qt.usNVDA      = 73 字段快照（[1]=中文名，[4]=昨收，[2]=市场码）

每行 3 段：**时间, 价格, 累计成交量**。时间和东财一样是**北京时间**，
0930 对应美东 09:30 开盘。条数也一致（391），所以换源没有丢信息。

两个必须挡掉的坑
----------------
1. **退化响应**。`code=usBRK_B`（下划线写法）不会报错，而是返回
   `code=0` + `keys=['usBRK_B']` + **1 行 `" 0.000 0"`**。只看 `code`
   会以为成功，于是画出「一条 0 元的线」。所以这里要求
   **返回的键必须与请求的代码完全一致**，且**末行价格 > 0**。
2. **均价要自己算**。腾讯只给「累计成交量」，没有均价字段
   （东财原来直接给）。这里按 `Δ量 × 价` 累加出 VWAP ——
   这是标准算法，不是估算，但前提是每行的价格确实是那一分钟的成交价。
   页面上标的是「均价（按分钟量加权）」，不假装它是官方值。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from core import http, market_clock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = PROJECT_ROOT / "data" / "intraday"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_UA = dict(http._UA)

_MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/usMinute/query"

# 退化响应的**正确判据不是行数** —— 这一条是被实测推翻后改的。
#
# 原来写的是「少于 30 行就拒绝」（理由是正常交易日 390~391 行、半日市约 210 行）。
# 它漏掉了「**刚开盘**」这个状态：09:31 打源站，`data` 只有 4 行（`0930..0933`），
# 那是当天真真实实走了 4 分钟，却被判成退化响应 —— 于是开盘头半小时分时面板
# 一直是空的，而所有服务端断言都是绿的（线上表现 = 用户看到一块空白）。
#
# 真正的退化长这样：`usBRK_B`（下划线写法）返回**一行 `0.000`** ——
# 特征不是「行数少」，是「价格全是 0」。所以判据改成两条：
#   1. 至少 2 行（1 个点连不成线）
#   2. 至少有**一行价格 > 0**（这才是挡空壳的那一条）
_MIN_ROWS = 2


def _row_price(raw) -> float:
    """从 `"0930 216.28 2258400"` 里取价格；取不到就当 0（等价于无效行）。"""
    parts = str(raw).split()
    if len(parts) < 2:
        return 0.0
    try:
        return float(parts[1])
    except ValueError:
        return 0.0

_LOCK = threading.Lock()
_MEM: dict[str, tuple[float, dict]] = {}


def _ttl() -> int:
    """分时缓存时长：交易时段 1 分钟（线要往前走），休市 10 分钟。"""
    state = market_clock.market_state().get("state")
    return 60 if state in ("pre", "open", "post") else 600


def _dig(data: dict, want: str) -> dict | None:
    """
    从返回体里挖出我们请求的那只票，**要求键名完全一致**。

    这一步就是上面说的坑 1：`usBRK_B` 会返回一个同名但只有 1 行的空壳，
    如果按「有 data 就算成功」来判断，就会画出一条 0 元的线。
    """
    node = (data.get("data") or {}).get(want)
    if not isinstance(node, dict):
        return None
    inner = node.get("data")
    if not isinstance(inner, dict):
        return None
    rows = inner.get("data")
    if not isinstance(rows, list) or len(rows) < _MIN_ROWS:
        return None
    if not any(_row_price(r) > 0 for r in rows):
        return None                      # 全是 0 价 = 空壳，不是「刚开盘」
    return node


def _fetch_one(ticker: str) -> dict | None:
    """
    按 `us<代码>` 取一次。点号形式的类别股（BRK.B）腾讯直接认，
    下划线形式（BRK_B）会被它当成另一个不存在的代码并返回 1 行 0.000 的空壳 ——
    所以用户输进来的 `BRK-B` 统一归一成点号，不要让它走到下划线那条路上去。
    """
    want = f"us{ticker.upper().replace('-', '.')}"
    d = http.safe_json(
        f"{_MINUTE_URL}?code={want}",
        headers={**_UA, "Referer": "https://gu.qq.com/"},
        timeout=12,
    )
    if not isinstance(d, dict):
        return None
    node = _dig(d, want)
    if not node:
        return None
    node = dict(node)
    node["_code"] = want
    return node


def _parse(node: dict, ticker: str) -> tuple[list[dict], dict]:
    """
    把 `["0930 214.18 4915335", ...]` 解成点列 + 元信息。

    均价（VWAP）= Σ(Δ量 × 价) / 累计量。第一行的 Δ量就是它自己的累计量
    （开盘集合竞价的量），所以 `prev` 从 0 起。
    """
    rows = ((node.get("data") or {}).get("data")) or []
    code = node.get("_code") or ""
    snap = ((node.get("qt") or {}).get(code)) or []

    def _f(i):
        try:
            v = (snap[i] or "").strip()
            return float(v) if v else None
        except (IndexError, ValueError):
            return None

    points: list[dict] = []
    amount = 0.0
    prev_cum = 0.0
    for raw in rows:
        parts = str(raw).split()
        if len(parts) < 3:
            continue
        try:
            hhmm = parts[0].zfill(4)
            price = float(parts[1])
            cum = float(parts[2])
        except ValueError:
            continue
        if price <= 0:
            continue                      # 集合竞价前/停牌时的 0 值行，丢掉
        dv = cum - prev_cum
        if dv < 0:                        # 理论上不该出现；真出现就当这一分钟是新的一段
            dv = cum
        amount += price * dv
        prev_cum = cum
        points.append({
            "t": f"{hhmm[:2]}:{hhmm[2:]}",     # HH:MM，直接给前端用
            "price": round(price, 4),
            "avg": round(amount / cum, 4) if cum > 0 else None,
            "volume": round(dv, 2),            # 这一分钟的成交量（画量柱用）
            "cum": round(cum, 2),              # 当日累计成交量
        })

    meta = {
        "name": (snap[1].strip() if len(snap) > 1 else "") or "",
        "pre_close": _f(4),
        "open": _f(5),
        "high": _f(33),
        "low": _f(34),
        "market": (snap[2].strip() if len(snap) > 2 else "") or "",
        "date": str(((node.get("data") or {}).get("date")) or ""),
    }
    return points, meta


def _day_note(src_date) -> str:
    """
    「画的是哪一天的线」这句话必须跟着**实际拿到的那一天**走。

    以前这里是写死的一句「它是最近一个完整交易日的数据；当日那条线要等开盘后
    才会出现」—— 那是「行数必须 ≥30」那个旧判据下的**结论**：开盘头半小时根本
    取不到数，所以屏幕上永远是上一日。判据放宽以后，开盘几分钟就能拿到当天那条
    线，同一句话就变成了错的 —— 一句写死的解释，会在上游行为变化后悄悄说谎。
    """
    d = str(src_date or "").strip()
    now = market_clock.now_ny()
    today = now.strftime("%Y%m%d") if now is not None else ""
    if d and today and d == today:
        return "画的是**当日**这条线（只画已走完的部分，还没收盘）。"
    if len(d) == 8 and d.isdigit():
        return (f"源站给的是 {d[:4]}-{d[4:6]}-{d[6:]} 那一天；"
                f"当日那条线要等开盘后才会出现。")
    return "源站没给出日期，无法判断这是哪一天的线。"


def get_intraday(ticker: str, use_cache: bool = True) -> dict:
    """
    取当日（或最近一个完整交易日）的 1 分钟分时。

    `points` 每项 `{t, price, avg, volume, cum}`，`t` 是 **HH:MM 北京时间** ——
    不做时区换算，换过去只会让用户对不上自己的行情软件。
    """
    ticker = (ticker or "").upper().strip()
    if not ticker:
        return {"ok": False, "error": "缺少 ticker"}

    ttl = _ttl()
    if use_cache:
        with _LOCK:
            hit = _MEM.get(ticker)
        if hit and time.time() - hit[0] < ttl:
            out = dict(hit[1])
            out["cache_age"] = round(time.time() - hit[0], 1)
            out["cached"] = True
            return out

    node = _fetch_one(ticker)
    if node is None:
        return {
            "ok": False,
            "ticker": ticker,
            "error": "没有取到分时数据（腾讯未覆盖该标的，或返回的是退化响应）",
            "source": "tencent",
            "as_of": time.time(),
        }

    points, meta = _parse(node, ticker)
    if not points:
        return {
            "ok": False, "ticker": ticker,
            "error": "分时原始数据里没有有效的价格点",
            "source": "tencent", "as_of": time.time(),
        }

    pre_close = meta.get("pre_close")
    out = {
        "ok": True,
        "ticker": ticker,
        "name": meta.get("name") or "",
        "market": meta.get("market") or "",
        "date": meta.get("date") or "",
        "pre_close": pre_close,
        "open": meta.get("open"),
        "high": meta.get("high"),
        "low": meta.get("low"),
        "points": points,
        "start": points[0]["t"],
        "end": points[-1]["t"],
        "last": points[-1]["price"],
        "last_pct": (round((points[-1]["price"] - pre_close) / pre_close * 100, 2)
                     if pre_close else None),
        "source": "tencent",
        "as_of": time.time(),
        "cached": False,
        "cache_age": 0.0,
        "time_zone": "北京时间",
        "note": ("1 分钟粒度的分时，横轴是北京时间（09:30 起 = 美东开盘）。"
                 "均价是按分钟成交量加权的自算值，不是官方字段。"
                 + _day_note(meta.get("date"))),
    }
    with _LOCK:
        _MEM[ticker] = (time.time(), dict(out))
    return out


def drop_cache(ticker: str | None = None) -> None:
    """清缓存（测试与「强制刷新」用）。"""
    with _LOCK:
        if ticker:
            _MEM.pop(ticker.upper(), None)
        else:
            _MEM.clear()
