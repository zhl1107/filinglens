# -*- coding: utf-8 -*-
"""
全市场代码索引：给搜索框做「输入一两个字母就出一串公司」的本地联想。

为什么不复用现有的 `/api/search`
--------------------------------
那条路走腾讯 smartbox + 新浪 suggest，它们返回的是**源站自己排好的前 10 条**，
而且偏向「精确代码 / 名字匹配」。实测输入 `s` 得到 `S, SKHY, SPCX, AAGAF, AGMRF, .IXIC`
—— SNDK 根本不在里面，用户要的「输入 s 就有一堆 S 开头的公司」做不到。

要按字母前缀列出一批公司，必须有一份**全市场清单**在本地。

数据源
------
Nasdaq screener 的下载模式一次能拿全市场：

    https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&offset=0&download=true

实测（2026-10-21）返回 **6,956 只**，字段含 symbol / name / marketCap / sector / industry。
一次请求约 50 秒（走海外代理），所以**必须落盘缓存**（默认 24 小时），
绝不能在每次按键时去打它。

为什么本地那份要按市值排序
--------------------------
输入 `s` 会有 541 只命中。用户想看的是 SNDK、SBUX 这种，不是一堆壳公司。
所以结果按**市值从大到小**排，前 20 条就是最可能有用的那些。

冷启动怎么办
------------
第一次（或缓存过期后）没有索引可用。这时 `search()` 返回空列表，
由调用方回落到原来的联网检索 —— **宁可少几条联想，也不能让搜索框卡 50 秒**。
索引在后台线程里建，建完自动生效。
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from core import http

ROOT = Path(__file__).resolve().parents[1]
INDEX_PATH = ROOT / "data" / "symbols.json"

# 一天一刷：成份与市值变动对「联想」这个用途来说，一天完全够用
TTL = 24 * 3600

_LOCK = threading.Lock()
_STATE: dict = {"building": False, "at": 0.0, "error": None}

# 进程内缓存：q -> 结果。键包含 limit，避免不同 limit 互相污染。
_MEM: dict[str, list[dict]] = {}
_MEM_MAX = 200


def _cap(raw) -> float:
    """`"198,427,510,449.00"` → 数字；解析不了当 0（排到最后）。"""
    try:
        return float(str(raw or "").replace(",", "").replace("$", "").strip() or 0)
    except ValueError:
        return 0.0


def _load() -> list[dict]:
    """内存 → 磁盘。读不到就返回空列表（调用方回落）。"""
    try:
        if not INDEX_PATH.exists():
            return []
        obj = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or obj.get("schema") != 1:
            return []
        return obj.get("rows") or []
    except (OSError, ValueError):
        return []


def build(force: bool = False) -> int:
    """
    拉一次全市场清单并落盘。返回条数（失败返回 0，不抛）。

    `force=False` 时，缓存还在 TTL 内就直接用，不发请求。
    """
    if not force:
        try:
            if INDEX_PATH.exists() and time.time() - INDEX_PATH.stat().st_mtime < TTL:
                rows = _load()
                if rows:
                    return len(rows)
        except OSError:
            pass

    try:
        r = http.get(
            "https://api.nasdaq.com/api/screener/stocks",
            params={"tableonly": "true", "limit": "10000", "offset": "0", "download": "true"},
            headers={"Accept": "application/json, text/plain, */*"},
            timeout=120, retries=0, overseas=True,
        )
        data = (r.json() or {}).get("data") or {}
        raw = data.get("rows") or (data.get("table") or {}).get("rows") or []
    except Exception as exc:                                   # noqa: BLE001
        with _LOCK:
            _STATE["error"] = f"{type(exc).__name__}: {exc}"[:160]
        return 0

    rows = []
    for it in raw:
        sym = str(it.get("symbol") or "").strip().upper()
        if not sym:
            continue
        rows.append({
            "ticker": sym,
            "name": str(it.get("name") or "").strip(),
            "market_cap": _cap(it.get("marketCap")),
            "sector": str(it.get("sector") or "").strip(),
            # 名字末尾那串「Common Stock / Class A」对搜索没用，留着占地方
            "short_name": _short_name(str(it.get("name") or "")),
        })
    if not rows:
        with _LOCK:
            _STATE["error"] = "源站返回空清单"
        return 0

    rows.sort(key=lambda x: x["market_cap"], reverse=True)
    try:
        INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = INDEX_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"schema": 1, "built_at": time.time(), "rows": rows},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(INDEX_PATH)
    except OSError as exc:
        with _LOCK:
            _STATE["error"] = f"写入索引失败：{exc}"

    with _LOCK:
        _STATE["at"] = time.time()
        _STATE["error"] = None
        _MEM.clear()
    return len(rows)


def ensure_async() -> None:
    """缓存缺失或过期时，起一个后台线程去建；同一时刻只建一份。"""
    try:
        fresh = INDEX_PATH.exists() and time.time() - INDEX_PATH.stat().st_mtime < TTL
    except OSError:
        fresh = False
    if fresh:
        return
    with _LOCK:
        if _STATE["building"]:
            return
        _STATE["building"] = True

    def run():
        try:
            build(force=True)
        finally:
            with _LOCK:
                _STATE["building"] = False

    threading.Thread(target=run, name="symbol-index", daemon=True).start()


def _short_name(name: str) -> str:
    """去掉「Common Stock / Class A / American Depositary Shares」这类尾巴。"""
    cut = name
    for tail in (" Common Stock", " Class A", " Class B", " Class C",
                 " Capital Stock", " Stock", " American Depositary Shares",
                 " Ordinary Shares", " Depository Receipt", " ADR"):
        if cut.endswith(tail):
            cut = cut[: -len(tail)]
    return cut.strip() or name


# 这些词在名字里到处都是（每只股票都叫 "... Stock"），拿它们当匹配依据
# 会让「输入 s」命中 GOOG —— 因为 "Alphabet Inc. Class C Capital Stock" 里有 Stock。
# 所以名字匹配时先剔掉它们。
_NOISE_WORDS = {
    "stock", "stocks", "inc", "inc.", "corp", "corp.", "corporation", "company",
    "co", "co.", "class", "common", "shares", "share", "the", "and", "of", "for",
    "lp", "plc", "ltd", "ltd.", "limited", "holdings", "group", "capital",
    "american", "depositary", "ordinary", "adr", "ads", "new", "com", "se",
}


def _name_words(name: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9&']+", (name or "").lower())
            if w not in _NOISE_WORDS and len(w) > 1]


def _score(q: str, row: dict) -> int:
    """
    越小越靠前；0 = 不命中。

    ★ 两个坑（都实测踩过）：
      1. `q` 是小写的，`symbol` 是大写的 —— 不统一大小写的话
         「SNDK」一条都匹配不到（`"SNDK".startswith("sndk")` 为 False）。
      2. 单字母必须**只走代码前缀**。若允许名字匹配，`s` 会命中所有名字里
         带 "Stock" 的公司（GOOG、TSM 全进来），真正想要的 SNDK/SBUX 被挤掉。
    """
    ql = (q or "").lower()
    if not ql:
        return 0
    sym = row["ticker"].lower()
    name = (row.get("short_name") or row.get("name") or "").lower()
    words = _name_words(name)

    if sym == ql:
        return 1
    if sym.startswith(ql):
        return 2
    # 单字符：只认代码前缀，避免噪声
    if len(ql) < 2:
        return 0
    if any(w.startswith(ql) for w in words):
        return 3
    if len(ql) >= 3 and ql in name:
        return 4
    if ql in sym:
        return 5
    return 0


def search(q: str, limit: int = 20) -> list[dict]:
    """
    本地联想。索引还没建好时返回 []（调用方回落到联网检索）。

    结果按「匹配优先级 → 市值倒序」排：输入 `s` 时，
    SNDK / SBUX 这类大票排在前面，壳公司沉底。
    """
    q = (q or "").strip().lower()
    if not q:
        return []
    key = f"{q}|{limit}"
    with _LOCK:
        hit = _MEM.get(key)
    if hit is not None:
        return hit

    ensure_async()                     # 顺手确保后台在建（已新鲜则立即返回）
    rows = _load()
    if not rows:
        return []

    scored = []
    for row in rows:
        s = _score(q, row)
        if s:
            scored.append((s, -row["market_cap"], row))
    scored.sort(key=lambda x: (x[0], x[1]))
    out = [{
        "ticker": r["ticker"],
        "name": r.get("short_name") or r.get("name") or r["ticker"],
        "market_cap": r["market_cap"],
        "sector": r.get("sector") or "",
        "source": "index",
    } for _, _, r in scored[:limit]]

    with _LOCK:
        if len(_MEM) > _MEM_MAX:
            _MEM.clear()
        _MEM[key] = out
    return out


def stats() -> dict:
    rows = _load()
    try:
        at = INDEX_PATH.stat().st_mtime
    except OSError:
        at = 0
    with _LOCK:
        return {
            "count": len(rows),
            "built_at": at,
            "age_hours": round((time.time() - at) / 3600, 1) if at else None,
            "building": _STATE["building"],
            "error": _STATE["error"],
        }
