# -*- coding: utf-8 -*-
"""探针：环境变量代理（WorkBuddy 透明代理）到底会不会劫持"国内站直连"。

背景
----
本沙箱给子进程注入了
    HTTP_PROXY / HTTPS_PROXY / http_proxy / https_proxy = http://127.0.0.1:61935
requests 默认 trust_env=True，会**自动**读这四个变量。

于是出现一个很反直觉的现象：
    requests.get(url, proxies=None)   # 显式写 None，照样被代理
因为 proxies=None 只表示"这次调用不覆盖"，不代表"禁用环境代理"。

四种写法打同一个 URL（东方财富分时，国内站，必须直连），只信实测：
    A. requests 裸调（trust_env 默认 True）           → 预期：被代理
    B. requests + proxies=None                        → 预期：仍然被代理（关键结论）
    C. requests.Session() + trust_env=False           → 预期：直连成功
    D. urllib + ProxyHandler({})                      → 预期：直连成功（不依赖 requests）

另外打一次海外站（Nasdaq），确认代理不是"坏的"，只是"路由策略不同"。
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

CN_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/trends2/get"
    "?secid=105.NVDA&fields1=f1,f2,f3,f4,f5,f6,f7,f8"
    "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=1&iscr=0"
)
CN_HEADERS = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}

US_URL = (
    "https://api.nasdaq.com/api/news/topic/articlebysymbol"
    "?q=NVDA%7CSTOCKS&offset=0&limit=3&fallback=true"
)
US_HEADERS = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
US_PROXY = "http://127.0.0.1:7897"


def _env_snapshot() -> dict:
    return {k: v for k, v in os.environ.items() if "proxy" in k.lower() and "MCP" not in k}


def probe(label: str, fn) -> dict:
    t0 = time.time()
    try:
        r = fn()
        return {"case": label, "ok": True, "ms": int((time.time() - t0) * 1000), **r}
    except Exception as e:  # noqa: BLE001
        return {
            "case": label,
            "ok": False,
            "ms": int((time.time() - t0) * 1000),
            "error": f"{type(e).__name__}: {e}"[:180],
        }


def points_ok(text: str) -> dict:
    try:
        d = json.loads(text)
    except Exception:  # noqa: BLE001
        return {"status": 200, "note": "非 JSON", "head": text[:120]}
    data = d.get("data") or {}
    tr = data.get("trends") or []
    return {
        "status": 200,
        "code": data.get("code"),
        "pre_close": data.get("preClose"),
        "points": len(tr),
        "first": (tr[0].split(",")[0] if tr else None),
        "last": (tr[-1].split(",")[0] if tr else None),
    }


def main() -> None:
    print("=" * 74)
    print("环境代理变量：")
    for k, v in _env_snapshot().items():
        print(f"    {k} = {v}")
    print(f"requests.__version__ = {requests.__version__}")

    print("=" * 74)
    print("【对照组 A/B】同样打东财分时（国内站），看 proxies 参数到底管不管用")
    print("-" * 74)

    cases = []

    # A. 裸调：完全交给 requests 自己决定
    cases.append(
        probe("A 裸调 requests.get(..., timeout=12)", lambda: points_ok(
            requests.get(CN_URL, headers=CN_HEADERS, timeout=12).text
        ))
    )

    # B. proxies=None —— 上一轮就是死在这里，以为写了 None 就等于直连
    cases.append(
        probe("B proxies=None（上一轮的写法）", lambda: points_ok(
            requests.get(CN_URL, headers=CN_HEADERS, timeout=12, proxies=None).text
        ))
    )

    # C. Session + trust_env=False
    def _case_c():
        s = requests.Session()
        s.trust_env = False
        return points_ok(s.get(CN_URL, headers=CN_HEADERS, timeout=12).text)

    cases.append(probe("C Session(trust_env=False)", _case_c))

    # D. 不依赖 requests：urllib + ProxyHandler({})
    def _case_d():
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        op.addheaders = list(CN_HEADERS.items())
        ctx = ssl.create_default_context()
        op.add_handler(urllib.request.HTTPSHandler(context=ctx))
        with op.open(CN_URL, timeout=12) as r:
            return points_ok(r.read().decode("utf-8", "replace"))

    cases.append(probe("D urllib ProxyHandler({})", _case_d))

    for c in cases:
        flag = "OK " if c["ok"] and c.get("points") else "XX "
        print(f"  {flag} {c['case']}")
        print(f"       {c['ms']}ms  {json.dumps({k:v for k,v in c.items() if k not in ('case','ok','ms')}, ensure_ascii=False)}")

    print("=" * 74)
    print("【对照组 E】海外站（Nasdaq）走本机 Clash 代理 7897 —— 确认代理本身是好的")
    print("-" * 74)

    def _case_e():
        s = requests.Session()
        s.trust_env = False
        r = s.get(US_URL, headers=US_HEADERS, timeout=15,
                  proxies={"http": US_PROXY, "https": US_PROXY})
        rows = ((r.json().get("data") or {}).get("rows") or [])
        return {"status": r.status_code, "rows": len(rows),
                "title0": (rows[0].get("title") or "")[:60] if rows else None}

    e = probe("E Nasdaq 经 127.0.0.1:7897", _case_e)
    print(f"  {'OK ' if e['ok'] else 'XX '} {e['case']}")
    print(f"       {e['ms']}ms  {json.dumps({k:v for k,v in e.items() if k not in ('case','ok','ms')}, ensure_ascii=False)}")

    print("=" * 74)
    print("结论：看 B 是否失败、C/D 是否成功。")
    print("    B 失败 + C/D 成功  → 必须用 Session(trust_env=False)，proxies=None 无效")
    print("    B 也成功           → 上一轮的失败另有原因（如源站限流），要换思路查")
    print("=" * 74)


if __name__ == "__main__":
    main()
