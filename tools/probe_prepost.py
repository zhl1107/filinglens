"""
探盘前/盘后行情源：把各家的原始返回打出来看字段，不猜。

跑法：./.venv/Scripts/python.exe tools/probe_prepost.py NVDA
"""

from __future__ import annotations

import sys
import time

import requests

TICKER = (sys.argv[1] if len(sys.argv) > 1 else "NVDA").upper()
SES = requests.Session()
SES.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
})

# 美股数据源都在境内，直连即可；yfinance 那类才要走代理
PROXY = None


def show(name: str, url: str, headers: dict | None = None, enc: str | None = None):
    print("=" * 72)
    print(f"【{name}】")
    print(f"  URL: {url}")
    t0 = time.time()
    try:
        r = SES.get(url, headers=headers or {}, timeout=12, proxies=PROXY)
        dt = time.time() - t0
        print(f"  HTTP {r.status_code}  {len(r.content)}B  {dt:.2f}s")
        if enc:
            r.encoding = enc
        body = r.text.strip()
        print(f"  --- 原文（前 900 字符）---")
        print("  " + body[:900].replace("\n", "\n  "))
        return body
    except Exception as exc:
        print(f"  ❌ {type(exc).__name__}: {exc}")
        return ""


def main() -> None:
    low = TICKER.lower()
    dot = TICKER.replace(".", "").replace("-", "")

    # 1) 新浪：美股报价。gb_ 前缀，GBK，必须带 Referer
    show(
        "新浪 hq.sinajs.cn（美股报价）",
        f"https://hq.sinajs.cn/list=gb_{low}",
        headers={"Referer": "https://finance.sina.com.cn"},
        enc="gbk",
    )

    # 2) 腾讯：美股报价
    show("腾讯 qt.gtimg.cn（美股报价）", f"https://qt.gtimg.cn/q=us{TICKER}", enc="gbk")

    # 3) 腾讯：美股分时（盘前盘后可能在这里）
    show(
        "腾讯 美股分时 UsMinute",
        f"https://web.ifzq.gtimg.cn/appstock/app/UsMinute/query?code=us{TICKER}",
    )

    # 4) 东财：个股快照。f43 最新价 / f44 高 / f45 低 / f46 开 / f60 昨收
    show(
        "东财 push2 stock/get（快照）",
        "https://push2.eastmoney.com/api/qt/stock/get"
        f"?secid=105.{TICKER}&fields=f43,f44,f45,f46,f47,f48,f57,f58,f60,f169,f170,f171",
    )

    # 5) 东财：美股实时列表（带 f2 最新价 / f3 涨跌幅）
    show(
        "东财 push2 clist（美股列表）",
        "https://push2.eastmoney.com/api/qt/clist/get"
        "?pn=1&pz=3&fs=m:105&fields=f12,f13,f14,f2,f3,f4,f5,f6",
    )

    # 6) 新浪：美股分时（1 分钟线）
    show(
        "新浪 美股分时",
        "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/x=/US_MinKService.getMinK"
        f"?symbol={TICKER}&type=5",
    )

    print("=" * 72)


if __name__ == "__main__":
    main()
