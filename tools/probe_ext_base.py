"""
探测：新浪延长时段块 [21..27] 的涨跌基准到底是哪一个。

上一轮把 [21..27] 硬编码成「盘后」，而 [15..18] 当成「盘前」——
实测 [15..18] 恒为 `0.00`，于是盘前时段根本没有盘前价可取，页面回退显示
上一交易日的常规收盘价，整段盘前一动不动。

这个脚本同时验证一件更关键的事：延长时段块的涨跌幅/涨跌额是相对
`[1] last`（最近一次常规收盘）还是相对 `[26] preclose`（再往前一次的收盘）算的。
这决定了 `_ext_block()` 该拿谁当基准。

跑法：
    ./.venv/Scripts/python.exe tools/probe_ext_base.py [代码 ...]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import market_clock, quotes  # noqa: E402

CODES = sys.argv[1:] or ["NVDA", "AAPL", "TSLA"]

IDX = {21: "ext_price", 22: "ext_pct", 23: "ext_amt", 24: "ext_time",
       25: "close_time", 26: "preclose", 27: "ext_vol"}


def dump(code: str) -> None:
    import requests

    headers = dict(quotes._UA)
    headers["Referer"] = "https://finance.sina.com.cn"
    r = requests.get(f"https://hq.sinajs.cn/list=gb_{code.lower()}",
                     headers=headers, timeout=12)
    r.encoding = "gbk"
    fields = r.text.split('"')[1].split(",")

    print(f"\n===== {code} —— 共 {len(fields)} 个字段 =====")
    print(f"  [1] last      = {fields[1]!r}     [2] pct = {fields[2]!r}"
          f"   [4] amt = {fields[4]!r}")
    print(f"  [3] quote_time= {fields[3]!r}（北京时间）")
    print(f"  [15..18] 盘前块 = {fields[15:19]}")
    for i, name in IDX.items():
        print(f"  [{i:2d}] {name:10s} = {fields[i]!r}")

    last = quotes._fnum(fields, 1)
    preclose = quotes._fnum(fields, 26)
    price = quotes._fnum(fields, 21)
    pct = quotes._fnum(fields, 22)
    amt = quotes._fnum(fields, 23)

    print(f"\n  —— 基准试算（价 {price}） ——")
    for label, base in (("[1] last", last), ("[26] preclose", preclose)):
        if not base:
            continue
        got_pct = (price - base) / base * 100
        got_amt = price - base
        ok_p = "✓" if pct is not None and abs(got_pct - pct) <= 0.06 else "✗"
        ok_a = "✓" if amt is not None and abs(got_amt - amt) <= 0.03 else "✗"
        print(f"  {label:14s} = {base:<10} → pct {got_pct:+.3f}% {ok_p}"
              f" / amt {got_amt:+.3f} {ok_a}")

    t = fields[24]
    print(f"\n  [24] = {t!r} → 判定为 {'盘前(pre)' if 'AM' in t else '盘后(post)'}")
    print(f"  当前美东：{market_clock.market_state().get('ny_time')} "
          f"（{market_clock.market_state().get('label')}）")


for c in CODES:
    try:
        dump(c)
    except Exception as exc:                     # noqa: BLE001
        print(f"{c} 探测失败：{exc}")
