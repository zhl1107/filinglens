# -*- coding: utf-8 -*-
"""
网络层：国内站直连，海外站走代理。

为什么值得单开一层
------------------
这个坑吃掉了一整轮排查，所以在这里写清楚，免得以后重踩。

本机（准确说，是任何跑在"带透明代理的沙箱"里的进程）会被注入环境变量：

    HTTP_PROXY / HTTPS_PROXY / http_proxy / https_proxy = http://127.0.0.1:xxxxx

`requests` 默认 `trust_env=True`，会**自动**读这四个变量。于是有两种看着对、
其实都没用的写法：

    requests.get(url, proxies=None)   # ← proxies=None 只表示"本次调用不覆盖代理设置"，
                                      #    不代表"禁用代理"。环境代理照样生效。
    requests.get(url)                 # ← 同理

实测对照（`tools/probe_proxy.py`，打东财分时）：

    A 裸调 requests.get              → ProxyError
    B requests.get(..., proxies=None)→ ProxyError      ← 证明 None 无效
    C Session(trust_env=False)       → 走直连 ✓
    D urllib + ProxyHandler({})      → 走直连 ✓

结论：**必须用 `Session` + `trust_env = False`**，这是唯一干净的做法。

另一条实测结论（`tools/probe_direct.py`，值得记住）
------------------------------------------------
本机对国内外的 TCP 与 TLS 都是通的（含 www.baidu.com / hq.sinajs.cn /
data.sec.gov），`trust_env=False` 之后新浪报价、SEC EDGAR 都能直连拿到数据。
**唯一的例外是东财的两个行情主机**（`push2his.eastmoney.com` /
`push2.eastmoney.com`）：TCP 通、TLS 通，但一发 HTTP 请求就被 RST ——
这是源站侧的拦截，不是本机网络问题。

所以本项目的数据源分工是：

    国内站（新浪 hq.sinajs.cn、腾讯 qt.gtimg.cn / web.ifzq.gtimg.cn、
            东财 search-api-web / newsapi）      → direct_session()
    海外站（Nasdaq api、yfinance）                → overseas_session()
    SEC EDGAR（国内外都能直连，但走代理更稳）      → overseas_session()

关于 Session 的线程安全
-----------------------
`requests.Session` 的**连接池**是线程安全的，但 session 上的可变状态
（cookies、默认 headers）不是。本项目的调用点分布在 Flask 的请求线程池和
行情推送的后台线程里，所以这里用 `threading.local()` **每线程一个 session** ——
既拿到了连接复用（同线程内 keep-alive），又完全绕开了这场争论。
"""

from __future__ import annotations

import json as _json
import os
import threading
import time

import requests
from requests.adapters import HTTPAdapter

# 与 quotes._UA 保持一致；放这里是为了让"国内站"的 UA/Referer 有统一出处
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_UA = {"User-Agent": USER_AGENT}

# 海外站用的本机代理（Clash 默认端口）。空字符串视为「没有代理」。
PROXY = os.environ.get("FILINGLENS_PROXY", "http://127.0.0.1:7897").strip() or None
_OVERSEAS_PROXIES = {"http": PROXY, "https": PROXY} if PROXY else None

# 连接池：行情推送是每秒一次的常驻长跑，连接复用比什么都重要。
# 反复新建 TCP+TLS 一次要 150~300ms，复用好只要个位数毫秒。
_POOL_CONNECTIONS = 8
_POOL_MAXSIZE = 16

_local = threading.local()


def _build(proxies: dict | None) -> requests.Session:
    s = requests.Session()
    # ★ 全篇最要紧的一行：不读 HTTP_PROXY / HTTPS_PROXY / http_proxy / https_proxy
    s.trust_env = False
    if proxies:
        s.proxies.update(proxies)
    adapter = HTTPAdapter(
        pool_connections=_POOL_CONNECTIONS,
        pool_maxsize=_POOL_MAXSIZE,
        max_retries=0,        # 重试交给调用方决定：行情推送那条路一秒一轮，绝不能内层重试
    )
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def direct_session() -> requests.Session:
    """国内站专用：真直连，无视环境变量代理。"""
    s = getattr(_local, "direct", None)
    if s is None:
        s = _local.direct = _build(None)
    return s


def overseas_session() -> requests.Session:
    """海外站专用：显式走本机代理（没配代理时退化成直连）。"""
    s = getattr(_local, "overseas", None)
    if s is None:
        s = _local.overseas = _build(_OVERSEAS_PROXIES)
    return s


def session(overseas: bool = False) -> requests.Session:
    return overseas_session() if overseas else direct_session()


def get(
    url: str,
    *,
    headers: dict | None = None,
    params: dict | None = None,
    timeout: float = 15.0,
    overseas: bool = False,
    retries: int = 0,
    encoding: str | None = None,
    referer: str | None = None,
) -> requests.Response:
    """
    统一的 GET。

    `retries=0`（默认）是**有意的**：实时行情那条路一秒一轮，
    内层重试会让一轮的耗时变成不可预测，宁愿让外层看到失败并如实上报。
    只有那些"慢一点没关系、但失败很显眼"的接口（历史 K 线、SEC 文档）
    才传 retries=1/2。
    """
    h = dict(_UA)
    if referer:
        h["Referer"] = referer
    if headers:
        h.update(headers)

    s = session(overseas=overseas)
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            r = s.get(url, headers=h, params=params, timeout=timeout)
            if encoding:
                r.encoding = encoding
            return r
        except Exception as exc:                      # noqa: BLE001
            last_exc = exc
            if attempt < retries:
                time.sleep(0.3 * (attempt + 1))
    raise last_exc if last_exc else RuntimeError("请求失败")


def get_text(url: str, **kw) -> str:
    return get(url, **kw).text


def get_json(url: str, **kw) -> object:
    return get(url, **kw).json()


def safe_json(url: str, **kw):
    """取 JSON，失败返回 None。适合"失败也不该炸"的旁路数据（新闻、分时）。"""
    try:
        r = get(url, **kw)
        return r.json()
    except Exception:                                 # noqa: BLE001
        return None


def safe_text(url: str, **kw) -> str | None:
    try:
        return get(url, **kw).text
    except Exception:                                 # noqa: BLE001
        return None


# ---------------------------------------------------------------------
# 自检：给 /api/health 用，也让"国内站到底通不通"有一条可执行的事实
# ---------------------------------------------------------------------

# 每个源给一个"最小请求"，只看能不能拿到预期形状的响应
_PROBES = (
    # (名称, url, 海外?, 判定函数)
    ("新浪报价", "https://hq.sinajs.cn/list=gb_nvda", False,
     lambda r: "hq_str_gb_nvda" in r),
    ("腾讯报价", "https://qt.gtimg.cn/q=usNVDA", False,
     lambda r: "v_usNVDA" in r),
    ("腾讯分时", "https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=usNVDA", False,
     lambda r: '"usNVDA"' in r),
    ("新浪美股新闻流", "https://feed.mix.sina.com.cn/api/roll/get?pageid=153&lid=2516&num=1&page=1",
     False, lambda r: '"result"' in r),
    ("Nasdaq 新闻", "https://api.nasdaq.com/api/news/topic/articlebysymbol"
                    "?q=NVDA%7CSTOCKS&offset=0&limit=1&fallback=true", True,
     lambda r: '"rows"' in r),
)


def selfcheck(timeout: float = 10.0) -> dict:
    """
    逐个源做一次真实请求，报告通不通。

    存在的意义：这个项目的数据源分布在"国内直连"和"海外代理"两侧，
    出问题时第一个要回答的问题永远是"是网络还是解析"。
    有了这个自检，一行命令就能分清。
    """
    out: dict = {"proxy": PROXY, "env_proxy_ignored": True, "sources": {}}
    for name, url, overseas, ok_if in _PROBES:
        t0 = time.time()
        entry: dict = {"overseas": overseas}
        try:
            r = get(url, timeout=timeout, overseas=overseas,
                    referer="https://finance.sina.com.cn" if "sinajs" in url else None)
            entry["http"] = r.status_code
            entry["ok"] = bool(ok_if(r.text))
        except Exception as exc:                      # noqa: BLE001
            entry["ok"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"[:160]
        entry["ms"] = int((time.time() - t0) * 1000)
        out["sources"][name] = entry
    out["ok_count"] = sum(1 for v in out["sources"].values() if v.get("ok"))
    out["total"] = len(_PROBES)
    return out


if __name__ == "__main__":                            # pragma: no cover
    print(_json.dumps(selfcheck(), ensure_ascii=False, indent=2))
