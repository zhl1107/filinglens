"""
把新浪美股报价（hq_str_gb_xxx）按位置逐字段解开，并做「是不是同一只票」的校验。

为什么必须校验：新浪这个接口的符号空间**和美股代码不是一一对应的**。
实测 `gb_evo` 返回的是 "Eaton Vance Ohio Municipal Income"（一只封闭式基金），
而不是 Evotec。照着用就会把完全无关的价格显示成用户要看的股票
—— 这正是上一轮「数据是假的」那类问题的翻版。

跑法：./.venv/Scripts/python.exe tools/probe_prepost_fields.py NVDA EVO BRK.B TSLA
"""

from __future__ import annotations

import sys
import time

import requests

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))

from core import quotes  # noqa: E402

SES = requests.Session()
SES.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn",
})

FIELD_HINTS = {
    0: "名称",
    1: "最新价",
    2: "涨跌幅%",
    3: "行情时间(北京)",
    4: "涨跌额",
    5: "今开",
    6: "最高",
    7: "最低",
    8: "52周最高",
    9: "52周最低",
    10: "成交量",
    11: "10日均量",
    12: "市值",
    13: "每股收益",
    14: "市盈率",
    15: "?15",
    16: "?16",
    17: "?17",
    18: "?18",
    19: "?19",
    20: "总股本",
    21: "?21",
    22: "盘后价",
    23: "盘后涨跌幅%",
    24: "盘后涨跌额",
    25: "盘后时间",
    26: "收盘时间",
    27: "昨收",
    28: "盘后成交量",
}


def fetch(ticker: str) -> list[str]:
    url = f"https://hq.sinajs.cn/list=gb_{ticker.lower()}"
    r = SES.get(url, timeout=12)
    r.encoding = "gbk"
    body = r.text
    if '"' not in body:
        return []
    return body.split('"')[1].split(",")


def main() -> None:
    tickers = [t.upper() for t in (sys.argv[1:] or ["NVDA", "EVO", "BRK.B", "TSLA"])]

    for tk in tickers:
        print("=" * 74)
        print(f"【{tk}】")
        f = fetch(tk)
        if not f:
            print("  ❌ 无返回")
            continue

        for i, val in enumerate(f):
            hint = FIELD_HINTS.get(i, "")
            if i < 30:
                print(f"  [{i:>2}] {val:<24} {hint}")

        # ---- 校验「这是不是同一只票」----
        # 用自家日 K 的最后一根收盘价做锚点：新浪这个接口如果映射到了别的标的，
        # 价格会差出量级，一眼就能看出来。
        try:
            df = quotes.get_price_history(tk, period="1y")
            anchor = float(df["close"].iloc[-1]) if not df.empty else None
            name = f[0] if f else ""
            last = float(f[1]) if f and f[1] else None
            ah = float(f[22]) if len(f) > 22 and f[22] else None
            print(f"  --- 校验 ---")
            print(f"  接口名称   : {name}")
            print(f"  日K最后收盘: {anchor}")
            print(f"  接口最新价 : {last}  盘后价: {ah}")
            if anchor and last:
                dev = abs(last - anchor) / anchor * 100
                print(f"  偏离       : {dev:.2f}%  → {'✅ 一致' if dev < 5 else '❌ 不一致，符号映射错了'}")
        except Exception as exc:
            print(f"  校验失败: {type(exc).__name__}: {exc}")

    print("=" * 74)
    print(f"抓取时刻(北京): {time.strftime('%Y-%m-%d %H:%M:%S')}")


if __name__ == "__main__":
    main()
