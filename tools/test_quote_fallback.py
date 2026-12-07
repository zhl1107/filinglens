"""
行情降级链的回归测试 —— 防止「残缺数据被当成正常结果」。

背景：这个 bug 真实发生过，而且症状非常像「你的数据是假的」：
新浪偶发失败 → 降级到腾讯 → 腾讯那个日 K 接口在 count 参数失效时**只返回 2 根**
→ 原来的逻辑「谁先返回非空就用谁」照单全收，还把这份 2 根写进了缓存
→ 接下来整个缓存周期，页面上的 K 线图都只有 2 根。

现在有三道防线，本脚本逐一验证：
  1. `_fetch_any` 按**行数**择优，不是「第一个非空就认」
  2. 残缺结果不许覆盖一份完整的缓存
  3. 缓存本身残缺时不能信，要重新联网取

跑法（不需要启动服务）：
    ./.venv/Scripts/python.exe tools/test_quote_fallback.py
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import quotes  # noqa: E402

PASS = 0
FAIL = 0
TICKER = "NVDA"
CACHE_FILE = quotes.PRICE_CACHE / f"{TICKER}.json"


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"✅ {label}" + (f"：{extra}" if extra else ""))
    else:
        FAIL += 1
        print(f"❌ {label}" + (f"：{extra}" if extra else ""))
    return ok


def cache_bars() -> int:
    """缓存里的 K 线根数。新旧两种格式都要能读（旧版是纯数组，新版带元信息）。"""
    try:
        obj = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if isinstance(obj, dict):
        return len(obj.get("rows") or [])
    return len(obj or [])


def make_bad_df(n: int = 2) -> pd.DataFrame:
    """伪造一份「腾讯式」的残缺结果。"""
    return pd.DataFrame(
        [
            {"date": f"2026-10-{10 + i}", "open": 1.0, "close": 1.0,
             "high": 1.0, "low": 1.0, "volume": 1.0}
            for i in range(n)
        ]
    )


def main() -> int:
    print("=" * 60)
    print(" 行情降级链回归测试")
    print("=" * 60)

    # ---------- 1. 择优：完整的一定压过残缺的 ----------
    print("\n【1】_fetch_any 是按行数择优，而不是「第一个非空就认」")
    calls: list[str] = []
    orig_sina, orig_tencent, orig_yf = (
        quotes._sina_fetch, quotes._tencent_fetch, quotes._yf_fetch,
    )
    try:
        # 新浪给 500 根、腾讯给 2 根 —— 必须选新浪
        quotes._sina_fetch = lambda t: make_bad_df(500)
        quotes._tencent_fetch = lambda t: make_bad_df(2)
        quotes._yf_fetch = lambda t, p: make_bad_df(3)
        best, src, attempts = quotes._fetch_any(TICKER, "1y")
        check(src == "sina" and len(best) == 500, "完整源胜出", f"选了 {src}，{len(best)} 根")

        # 新浪挂掉，只剩腾讯的 2 根和 yfinance 的 3 根 —— 选多的那个
        def boom(_t):
            raise RuntimeError("模拟新浪超时")

        quotes._sina_fetch = boom
        best, src, attempts = quotes._fetch_any(TICKER, "1y")
        check(src == "yfinance" and len(best) == 3,
              "新浪挂了就选次多的", f"选了 {src}，{len(best)} 根")
        check(any("sina" in a for a in attempts), "失败原因被记录下来", str(attempts))

        # 只剩腾讯 2 根 —— 仍然会返回（没有更好的了），但要能被上层判定为残缺
        quotes._yf_fetch = lambda t, p: pd.DataFrame()
        best, src, attempts = quotes._fetch_any(TICKER, "1y")
        check(len(best) == 2, "全军覆没时仍给出最好的一份", f"{src} {len(best)} 根")
    finally:
        quotes._sina_fetch, quotes._tencent_fetch, quotes._yf_fetch = (
            orig_sina, orig_tencent, orig_yf,
        )

    # ---------- 2. 残缺缓存不能信 ----------
    print("\n【2】缓存本身残缺时，要当它不存在并重新联网取")
    had_cache = CACHE_FILE.exists()
    backup = CACHE_FILE.read_bytes() if had_cache else None
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(make_bad_df(2).to_dict(orient="records")),
                              encoding="utf-8")
        check(cache_bars() == 2, "已铺好一份 2 根的残缺缓存")
        df = quotes.get_price_history(TICKER, period="1y")
        check(len(df) > 20, "取数时忽略了残缺缓存，重新联网", f"拿到 {len(df)} 根")
        check(cache_bars() > 20, "缓存被修复成完整数据", f"{cache_bars()} 根")
    finally:
        if backup:
            CACHE_FILE.write_bytes(backup)

    # ---------- 3. 残缺结果不许覆盖完整缓存 ----------
    print("\n【3】降级拿到残缺数据时，不许覆盖已有的完整缓存")
    before = cache_bars()
    if before < 20:
        print("   （跳过：本地没有可用的完整缓存样本）")
    else:
        old_mtime = time.time() - 99999
        os.utime(CACHE_FILE, (old_mtime, old_mtime))     # 装作已过期
        orig_fetch_any = quotes._fetch_any
        try:
            quotes._fetch_any = lambda t, p: (
                make_bad_df(2), "tencent", ["sina: RuntimeError", "tencent: 2 根"],
            )
            df = quotes.get_price_history(TICKER, period="1y")
            fr = quotes.price_freshness(TICKER)
            check(len(df) > 20, "返回给前端的是完整数据，不是那 2 根", f"{len(df)} 根")
            check(cache_bars() == before, "磁盘上的完整缓存没被覆盖", f"{cache_bars()} 根")
            check(fr.get("rejected") == "tencent", "如实上报「拒绝了哪个源」", str(fr.get("rejected")))
            check(fr.get("stale") is True, "如实上报「这份是旧缓存」")
        finally:
            quotes._fetch_any = orig_fetch_any
            now = time.time()
            os.utime(CACHE_FILE, (now, now))

    # ---------- 4. partial 标记 ----------
    print("\n【4】只有残缺数据时，要能被判定为 partial（前端据此告警）")
    orig_fetch_any = quotes._fetch_any
    try:
        quotes._fetch_any = lambda t, p: (make_bad_df(2), "tencent", ["sina: RuntimeError"])
        CACHE_FILE.unlink(missing_ok=True)      # 没有完整缓存可退回
        quotes.get_price_history(TICKER, period="1y")
        fr = quotes.price_freshness(TICKER)
        check(fr.get("partial") is True, "partial=True", json.dumps(fr, ensure_ascii=False))
    finally:
        quotes._fetch_any = orig_fetch_any
        CACHE_FILE.unlink(missing_ok=True)      # 让它下次重新联网取一份好的

    print("\n【5】命中本地缓存时，「数据源」不能是空的（回归）")
    orig_fetch_any = quotes._fetch_any
    had_cache = CACHE_FILE.exists()
    backup = CACHE_FILE.read_bytes() if had_cache else None
    try:
        CACHE_FILE.unlink(missing_ok=True)
        quotes._FETCH_INFO.clear()
        quotes._fetch_any = lambda t, p: (make_bad_df(300), "sina", ["sina: 300 根"])
        prov: dict = {}
        df = quotes.get_price_history(TICKER, period="max", provenance=prov)
        check(len(df) == 300, "先从源站取到完整数据", f"{len(df)} 根")
        check(prov.get("from_cache") is False, "联网取到的，from_cache 必须是 False")

        obj = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        wrote_src = obj.get("source") if isinstance(obj, dict) else None
        check(wrote_src == "sina", "缓存文件里连来源一起存了", f"source={wrote_src!r}")

        # 复现 /api/price 的真实顺序：取完行情，紧接着 get_splits() 会再读一次
        # 行情（正好命中刚写好的缓存）。以前这一步会把「刚联网取过」覆盖成
        # 「来自本地缓存」，于是页面在刚拉完数据时就说自己在用缓存。
        # 现在 provenance 是这次调用的快照，后面读多少次都改不动它。
        quotes.get_splits(TICKER)
        check(prov.get("from_cache") is False,
              "同请求内 get_splits 的二次读取不会把 from_cache 说反",
              f"from_cache={prov.get('from_cache')!r}")

        # 模拟「进程重启」：内存里的取数记录清空，只剩磁盘上那份缓存。
        # 这时如果 Cache 分支不记账，页面上「数据源」就是空的 —— 真实发生过。
        quotes._FETCH_INFO.clear()

        def must_not_fetch(_t, _p):
            raise AssertionError("缓存有效期间不该再联网取数")

        quotes._fetch_any = must_not_fetch
        prov3: dict = {}
        df2 = quotes.get_price_history(TICKER, period="max", provenance=prov3)
        fr = quotes.price_freshness(TICKER)
        check(len(df2) == 300, "缓存命中，拿到完整数据", f"{len(df2)} 根")
        check(prov3.get("from_cache") is True, "这一次确实是走缓存的")
        check(fr.get("source") == "sina",
              "缓存命中时仍说得出来源（而不是空白）", f"source={fr.get('source')!r}")
        check(fr.get("source_at") is not None, "并给出源站取数时刻")
        check(fr.get("partial") is False, "300 根不会被误判为残缺")
    finally:
        quotes._fetch_any = orig_fetch_any
        quotes._FETCH_INFO.clear()
        if backup is not None:
            CACHE_FILE.write_bytes(backup)
        else:
            CACHE_FILE.unlink(missing_ok=True)

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
