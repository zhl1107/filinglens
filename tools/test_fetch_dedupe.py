# -*- coding: utf-8 -*-
"""
行情并发取数合并：同一只票同一时刻只联网取一次。

背景（2026-10-20 实测）
----------------------
切票的瞬间，`/api/quote`（要拿最后一根收盘价当校验锚点）和 `/api/price`
（要画 K 线）会同时请求同一份历史。冷缓存下两边各自拉一遍 —— 实测多花约 2 秒，
而它们要的本来就是同一份数据。

修法见 `core/quotes.py` 的 `_inflight_begin/_inflight_end`：
先到的负责联网并落盘，后到的等它写完直接读缓存。

这个测试**不联网**：`_fetch_any` 换成会计数的假函数，磁盘缓存指到临时目录。
⚠ 上一版把 `_write_price_cache` 也 mock 成空操作，结果等待线程读不到缓存、
只能各自去联网 —— 测试红得对，但那是我 mock 错了，不是代码错了。
所以这里保留**真实的**读写缓存，只替换取数这一步。
"""

from __future__ import annotations

import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd                       # noqa: E402

from core import quotes                   # noqa: E402

PASS = FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}" + (f"  ← {extra}" if extra else ""))


def section(t: str) -> None:
    print(f"\n【{t}】")


def fake_frame(n: int = 300) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=n, freq="D").strftime("%Y-%m-%d")
    return pd.DataFrame({
        "date": dates, "open": [10.0] * n, "close": [10.0] * n,
        "high": [10.0] * n, "low": [10.0] * n, "volume": [1e6] * n,
    })


CALLS = {"n": 0}
_real_fetch = quotes._fetch_any
_real_cache = quotes.PRICE_CACHE
# 缓存目录必须放在**工作区内**：系统临时目录在某些沙箱里不可写，
# `_write_price_cache` 抛 PermissionError 后被 `except: pass` 吞掉，
# 等待线程读不到缓存就只能各自联网 —— 那样测出来的是环境问题，不是代码问题。
tmp = ROOT / "_probe" / "tmp_dedupe"
shutil.rmtree(tmp, ignore_errors=True)
tmp.mkdir(parents=True, exist_ok=True)
quotes.PRICE_CACHE = tmp


def slow_fetch(ticker, period):
    """假取数：睡 0.35s，统计调用次数。"""
    CALLS["n"] += 1
    time.sleep(0.35)
    return fake_frame(), "fake", ["fake: 300 根"]


quotes._fetch_any = slow_fetch

try:
    tk = "ZZTEST"

    section("并发合并：8 个线程只应触发 1 次联网")
    out: dict[int, int] = {}

    def worker(i):
        df = quotes.get_price_history(tk, period="2y", use_cache=True)
        out[i] = len(df)

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    t0 = time.time()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    cost = time.time() - t0

    check(len(out) == 8 and all(v > 0 for v in out.values()),
          "8 个线程都拿到了数据", str(out))
    check(CALLS["n"] == 1, f"联网只发生 1 次（实际 {CALLS['n']} 次）", str(CALLS["n"]))
    # 8 次串行会是 2.8s；合并后应接近一次取数的 0.35s
    check(cost < 1.2, f"总耗时接近单次取数（{cost:.2f}s < 1.2s）", f"{cost:.2f}s")
    check((tmp / f"{tk}.json").exists(), "缓存已落盘（等待者要靠它）")

    section("取完之后登记表必须清空，否则下一轮会一直等")
    with quotes._FETCH_LOCK:
        left = dict(quotes._INFLIGHT)
    check(not left, "没有残留的 in-flight 登记", str(left))

    section("第二次调用应走缓存，不再联网")
    before = CALLS["n"]
    df2 = quotes.get_price_history(tk, period="2y", use_cache=True)
    check(len(df2) > 0, "第二次也拿到数据")
    check(CALLS["n"] == before,
          f"没有新增联网（{CALLS['n']} == {before}）", str(CALLS["n"]))

    section("取数失败时不能让等待者永久卡住")
    # leader 抛异常 → 必须仍把事件 set 掉，等待者才能走「自己失败」的路径
    def boom(ticker, period):
        CALLS["n"] += 1
        time.sleep(0.1)
        raise RuntimeError("模拟取数失败")

    quotes._fetch_any = boom
    tk2 = "ZZFAIL"
    results = []

    def worker2():
        try:
            df = quotes.get_price_history(tk2, period="2y", use_cache=True)
            results.append(("empty", len(df)))
        except Exception as exc:                              # noqa: BLE001
            results.append(("raise", type(exc).__name__))

    ths2 = [threading.Thread(target=worker2) for _ in range(4)]
    t0 = time.time()
    for t in ths2:
        t.start()
    for t in ths2:
        t.join()
    cost2 = time.time() - t0
    check(len(results) == 4, "4 个线程都返回了（没有被永久挂住）", str(results))
    check(cost2 < 8, f"失败路径也在合理时间内结束（{cost2:.1f}s）", f"{cost2:.1f}s")
    with quotes._FETCH_LOCK:
        check(not dict(quotes._INFLIGHT), "失败后登记表也清空了",
              str(dict(quotes._INFLIGHT)))
finally:
    quotes._fetch_any = _real_fetch
    quotes.PRICE_CACHE = _real_cache
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 60)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 60)
sys.exit(1 if FAIL else 0)
