# -*- coding: utf-8 -*-
"""探针第二层：直连被 RemoteDisconnected 打断，到底是"沙箱出口拦截"还是"源站拒绝"。

上一层的结论：
    Session(trust_env=False) / urllib ProxyHandler({})  → 确实走了直连（错误类型从
    ProxyError 变成 RemoteDisconnected，说明代理层已经被绕开）
    但直连照样拿不到数据。

这一层要分清三种可能：
    (1) 沙箱出口只放行白名单域名 → 任何直连都被 RST，连 TCP 都建不起来
    (2) TCP/TLS 能建，但源站按 UA/Referer/IP 拒 → 握手成功、响应为空
    (3) 只是这个具体接口的问题 → 换成别的国内站/别的路径就通

做法：先用裸 socket 看 TCP 能不能建、TLS 能不能握，再逐个打不同站点，
把"卡在哪一层"钉死。
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def tcp_probe(host: str, port: int = 443, timeout: float = 6.0) -> dict:
    """只建 TCP，不做 TLS。能建起来 = 出口没在白名单上拦。"""
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            peer = s.getpeername()
        return {"tcp": "ok", "peer": peer, "ms": int((time.time() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"tcp": "fail", "error": f"{type(e).__name__}: {e}"[:120],
                "ms": int((time.time() - t0) * 1000)}


def tls_probe(host: str, port: int = 443, sni: str | None = None, timeout: float = 8.0) -> dict:
    """TCP + TLS 握手。握手成功 = 中间没有 TLS 层拦截。"""
    t0 = time.time()
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=sni or host) as ss:
                return {"tls": "ok", "version": ss.version(),
                        "alpn": ss.selected_alpn_protocol(),
                        "ms": int((time.time() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"tls": "fail", "error": f"{type(e).__name__}: {e}"[:140],
                "ms": int((time.time() - t0) * 1000)}


def direct_get(label: str, url: str, headers: dict | None = None, timeout: float = 12.0) -> dict:
    """真直连（trust_env=False + 空 proxies），打一个 URL。"""
    t0 = time.time()
    try:
        s = requests.Session()
        s.trust_env = False
        r = s.get(url, headers=headers or {"User-Agent": UA}, timeout=timeout,
                  proxies={"http": None, "https": None})
        return {"case": label, "ok": True, "status": r.status_code,
                "bytes": len(r.content), "ms": int((time.time() - t0) * 1000),
                "head": r.text[:100].replace("\n", " ")}
    except Exception as e:  # noqa: BLE001
        return {"case": label, "ok": False, "ms": int((time.time() - t0) * 1000),
                "error": f"{type(e).__name__}: {e}"[:140]}


def via_env_proxy(label: str, url: str, headers: dict | None = None, timeout: float = 15.0) -> dict:
    """走沙箱给的那个透明代理（61935）。"""
    t0 = time.time()
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    try:
        s = requests.Session()
        s.trust_env = False
        r = s.get(url, headers=headers or {"User-Agent": UA}, timeout=timeout,
                  proxies={"http": proxy, "https": proxy})
        return {"case": label, "ok": r.status_code < 400, "status": r.status_code,
                "bytes": len(r.content), "ms": int((time.time() - t0) * 1000),
                "head": r.text[:100].replace("\n", " ")}
    except Exception as e:  # noqa: BLE001
        return {"case": label, "ok": False, "ms": int((time.time() - t0) * 1000),
                "error": f"{type(e).__name__}: {e}"[:140]}


def main() -> None:
    print("=" * 74)
    print("第一问：出口的 TCP 层通不通？（不通 = 白名单拦截；通 = 往下看）")
    print("-" * 74)
    for host in ["push2his.eastmoney.com", "hq.sinajs.cn", "www.baidu.com",
                 "search-api-web.eastmoney.com", "data.sec.gov"]:
        print(f"  {host:32s} {json.dumps(tcp_probe(host), ensure_ascii=False)}")

    print("=" * 74)
    print("第二问：TLS 握手能不能完成？（TCP 通但握手失败 = TLS 层被中间人拦）")
    print("-" * 74)
    for host in ["push2his.eastmoney.com", "hq.sinajs.cn", "www.baidu.com", "data.sec.gov"]:
        print(f"  {host:32s} {json.dumps(tls_probe(host), ensure_ascii=False)}")

    print("=" * 74)
    print("第三问：真直连打不同站点 —— 是所有站都断，还是只有某几个")
    print("-" * 74)
    targets = [
        ("百度首页（最稳的对照组）", "https://www.baidu.com/", None),
        ("新浪报价（国内，要 Referer）", "https://hq.sinajs.cn/list=gb_nvda",
         {"User-Agent": UA, "Referer": "https://finance.sina.com.cn"}),
        ("东财分时（国内接口）",
         "https://push2his.eastmoney.com/api/qt/stock/trends2/get?secid=105.NVDA"
         "&fields1=f1,f2,f3,f4,f5,f6,f7,f8&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=1&iscr=0",
         {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}),
        ("SEC EDGAR（海外官方）", "https://data.sec.gov/submissions/CIK0001045810.json",
         {"User-Agent": "FilingLens research contact@example.com"}),
    ]
    for label, url, hdr in targets:
        print(f"  直连  {json.dumps(direct_get(label, url, hdr), ensure_ascii=False)}")

    print("=" * 74)
    print("第四问：同样这几个站，改走沙箱透明代理 61935")
    print("-" * 74)
    for label, url, hdr in targets:
        print(f"  代理  {json.dumps(via_env_proxy(label, url, hdr), ensure_ascii=False)}")

    print("=" * 74)


if __name__ == "__main__":
    main()
