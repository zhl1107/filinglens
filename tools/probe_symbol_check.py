"""
交叉验证：同一只票在新浪 / 腾讯 / 东财三家拿到的价格与名称是否一致。

动机：新浪美股接口的符号空间和美股代码不是一一对应（`gb_evo` 返回的是
"Eaton Vance Ohio Municipal Income"，不是 Evotec）。更麻烦的是**新浪的日 K
接口可能也映射到了同一个错误标的**，于是"拿自家日K当锚点"这种校验会假通过
—— 两边一起错，偏离 0.00%，看着毫无问题。
所以校验必须跨源做，不能自己跟自己比。

跑法：./.venv/Scripts/python.exe tools/probe_symbol_check.py EVO NVDA BRK.B TSM
"""

from __future__ import annotations

import json
import sys

import requests

SES = requests.Session()
SES.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
})


def sina(tk: str) -> dict:
    """新浪美股报价。返回名称 / 最新价 / 盘后价。"""
    try:
        r = SES.get(f"https://hq.sinajs.cn/list=gb_{tk.lower()}",
                    headers={"Referer": "https://finance.sina.com.cn"}, timeout=12)
        r.encoding = "gbk"
        f = r.text.split('"')[1].split(",")
        return {
            "name": f[0],
            "last": float(f[1]) if f[1] else None,
            "preclose": float(f[26]) if len(f) > 26 and f[26] else None,
            "after": float(f[21]) if len(f) > 21 and f[21] else None,
        }
    except Exception as exc:
        return {"err": f"{type(exc).__name__}: {exc}"}


def tencent(tk: str) -> dict:
    """腾讯美股报价。符号是 us<TICKER>，点号要去掉。"""
    sym = tk.replace(".", "").replace("-", "")
    try:
        r = SES.get(f"https://qt.gtimg.cn/q=us{sym}", timeout=12)
        r.encoding = "gbk"
        f = r.text.split('"')[1].split("~")
        return {
            "name": f[1],
            "code": f[2],
            "last": float(f[3]) if f[3] else None,
            "preclose": float(f[4]) if f[4] else None,
        }
    except Exception as exc:
        return {"err": f"{type(exc).__name__}: {exc}"}


def eastmoney(tk: str, mkt: int = 105) -> dict:
    """东财快照。f43 最新价（分）f58 名称 f60 昨收（分）。"""
    try:
        r = SES.get(
            "https://push2.eastmoney.com/api/qt/stock/get"
            f"?secid={mkt}.{tk}&fields=f43,f57,f58,f60,f169,f170",
            timeout=12,
        )
        d = (r.json() or {}).get("data") or {}
        if not d:
            return {"err": "无数据（该 secid 不存在）"}
        return {
            "name": d.get("f58"),
            "code": d.get("f57"),
            "last": (d.get("f43") or 0) / 100,
            "preclose": (d.get("f60") or 0) / 100,
        }
    except Exception as exc:
        return {"err": f"{type(exc).__name__}: {exc}"}


def main() -> None:
    tickers = [t.upper() for t in (sys.argv[1:] or ["NVDA", "EVO", "BRK.B", "TSM"])]
    for tk in tickers:
        print("=" * 74)
        print(f"【{tk}】")
        print(f"  新浪   : {json.dumps(sina(tk), ensure_ascii=False)}")
        print(f"  腾讯   : {json.dumps(tencent(tk), ensure_ascii=False)}")
        print(f"  东财105: {json.dumps(eastmoney(tk, 105), ensure_ascii=False)}")
        print(f"  东财106: {json.dumps(eastmoney(tk, 106), ensure_ascii=False)}")
    print("=" * 74)


if __name__ == "__main__":
    main()
