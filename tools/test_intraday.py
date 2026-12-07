# -*- coding: utf-8 -*-
"""
分时模块的单元测试 —— **全离线**，不联网。

为什么这个文件一条真请求都不打
------------------------------
分时这块最要紧的两个性质恰恰是「源站返回了什么形状」：
退化响应要挡掉、均价要自己算。这两件事**可以完全用构造数据钉住**，
而且只有构造数据能把「退化响应」这种偶发现象稳定复现出来 ——
真源只在特定代码上偶尔退化，靠真源测等于碰运气。

真源连通性由 `tools/test_stock_tools.py`（打真源）与
`uicheck/realtime.mjs`（真浏览器端到端）覆盖，不必在这里重复。

钉住的是这四条：
  1. `_dig` 挡住 `usBRK_B` 那种「1 行 0.000」的退化响应（**真实踩过的坑**）；
  2. `_fetch_one` 把 `BRK-B` 归一成 `usBRK.B`（下划线写法会拿到空壳）；
  3. `_parse` 的 VWAP 是 Σ(Δ量 × 价) / 累计量，且跳过 0 价行；
  4. 缓存的 TTL 与命中/未命中分支。

跑法（不需要启动服务、不需要联网）：
    ./.venv/Scripts/python.exe tools/test_intraday.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import intraday  # noqa: E402

PASS = 0
FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"✅ {label}" + (f"：{extra}" if extra else ""))
    else:
        FAIL += 1
        print(f"❌ {label}" + (f"：{extra}" if extra else ""))
    return ok


# ---------------------------------------------------------------------
# 构造数据
# ---------------------------------------------------------------------

def snap_for(name: str = "英伟达", market: str = "NVDA.OQ",
             preclose: str = "221.30", open_: str = "215.30",
             high: str = "218.47", low_: str = "212.85") -> list[str]:
    """造一份 73 字段的腾讯快照（只填 `_parse` 会读的那几个位置）。"""
    s = [""] * 60
    s[0] = "200"
    s[1] = name
    s[2] = market
    s[3] = "217.23"
    s[4] = preclose
    s[5] = open_
    s[6] = "127000000"
    s[30] = "2026-10-15 16:00:01"
    s[31] = "-4.07"
    s[32] = "-1.84"
    s[33] = high
    s[34] = low_
    s[35] = "USD"
    return s


def node_for(code: str, rows: list[str], name: str = "英伟达") -> dict:
    """造一份 `_dig` 认的节点结构。"""
    return {
        "_code": code,
        "data": {"date": "20261015", "data": rows},
        "qt": {code: snap_for(name=name, market=code[2:] + ".OQ")},
    }


def full_rows(n: int = 40) -> list[str]:
    """n 行正常的分钟数据（从 09:30 起、价 100 起、每分钟量 +1000）。"""
    out = []
    for i in range(n):
        mins = 9 * 60 + 30 + i
        out.append(f"{mins // 60:02d}{mins % 60:02d} 100.00 {1000 * (i + 1)}")
    return out


def main() -> int:
    print("=" * 60)
    print(" 分时模块单元测试（离线）")
    print("=" * 60)

    orig_safe_json = intraday.http.safe_json

    # ---------- 1. _dig 挡住退化响应 ----------
    # 这一组的判据改过一次：原来是「少于 30 行就拒绝」，被实测推翻了 ——
    # 刚开盘那几分钟本来就只有几行（09:31 实测 4 行），那是真数据。
    # 真正的退化特征是**价格全是 0**，不是行数少。
    print("\n【1】_dig：只认「键名完全一致 + 有有效价」的那一份")
    try:
        # 1a. usBRK_B 的真实退化形状：code=0、1 行 " 0.000 0"
        bad = {"code": 0, "data": {"usBRK_B": {"data": {"data": [" 0.000 0"]}}}}
        check(intraday._dig(bad, "usBRK_B") is None,
              "1 行的 0.000 空壳被挡掉（真实踩过的坑）")

        # 1a2. 空壳的另一种形状：行数凑够了，但价格全是 0 —— 仍然要挡
        zeros = {"data": {"usNVDA": {"data": {"data": [
            f"{9 * 60 + 30 + i} 0.000 0" for i in range(5)]}}}}
        check(intraday._dig(zeros, "usNVDA") is None,
              "5 行但价格全是 0，仍然不认（行数够不代表数据有效）")

        # 1a3. 只有 1 行有效价：1 个点连不成线，不认
        one = {"data": {"usNVDA": {"data": {"data": full_rows(1)}}}}
        check(intraday._dig(one, "usNVDA") is None, "只有 1 行有效价时不认（连不成线）")

        # 1b. 键名不一致 —— 请求 A 却返回了 B，绝不能认
        wrong = {"code": 0, "data": {"usNVDA": node_for("usNVDA", full_rows())}}
        check(intraday._dig(wrong, "usBRK_B") is None,
              "返回的键和请求的代码不一致时，不认")

        # 1c. ★ 刚开盘：行数少但价格有效 → **必须认下来**。
        #     旧判据（< 30 行就拒）在这里是错的，导致开盘头半小时分时面板空白。
        few = {"data": {"usNVDA": {"data": {"data": full_rows(4)}}}}
        got_few = intraday._dig(few, "usNVDA")
        check(isinstance(got_few, dict) and len(got_few["data"]["data"]) == 4,
              "★ 只有 4 行但价格有效 → 认（刚开盘就是这几行，实测过）")

        # 1d. 正常的应当认下来
        good = {"data": {"usNVDA": node_for("usNVDA", full_rows(40))}}
        got = intraday._dig(good, "usNVDA")
        check(isinstance(got, dict) and len(got["data"]["data"]) == 40,
              "40 行的正常响应被认下来")

        # 1d2. 行解析要能容忍脏行（非数字 / 字段不够），取得到等价于 0
        check(intraday._row_price("0930 216.28 2258400") == 216.28,
              "_row_price 取得到价", str(intraday._row_price("0930 216.28 2258400")))
        check(intraday._row_price("0930 abc 1") == 0.0
              and intraday._row_price("0930") == 0.0,
              "脏行 / 字段不够时返回 0（当成无效行）")

        # 1e. 结构缺失不能抛异常
        check(intraday._dig({"data": {"usNVDA": "not-a-dict"}}, "usNVDA") is None,
              "节点不是 dict 时返回 None 而不是崩")
        check(intraday._dig({}, "usNVDA") is None, "空返回体返回 None")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "退化响应防护", f"抛异常了：{type(exc).__name__} {exc}")

    # ---------- 2. 代码归一 ----------
    print("\n【2】_fetch_one：把 BRK-B 归一点号（下划线写法会拿到空壳）")
    seen: list[str] = []
    try:
        def fake_json(url, **kw):
            seen.append(url)
            code = url.split("code=")[-1]
            return {"data": {code: node_for(code, full_rows(40))}}

        intraday.http.safe_json = fake_json
        intraday._fetch_one("BRK-B")
        intraday._fetch_one("brk.b")
        intraday._fetch_one("NVDA")

        check(seen and seen[0].endswith("code=usBRK.B"),
              "BRK-B → usBRK.B", seen[0] if seen else "")
        check(seen[1].endswith("code=usBRK.B"), "brk.b 会先大写再归一", seen[1])
        check(seen[2].endswith("code=usNVDA"), "普通代码原样加 us 前缀", seen[2])
        check(not any("_" in s.split("code=")[-1] for s in seen),
              "绝不会发出下划线写法（那会拿到 1 行 0.000）")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "代码归一", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        intraday.http.safe_json = orig_safe_json

    # ---------- 3. VWAP 与点结构 ----------
    print("\n【3】_parse：均价 = Σ(Δ量 × 价) / 累计量")
    try:
        node = node_for("usNVDA", ["0930 100.00 1000",
                                   "0931 110.00 3000",
                                   "0932 105.00 4000"])
        points, meta = intraday._parse(node, "NVDA")

        check(len(points) == 3, "解出 3 个点", f"{len(points)} 个")
        check(points[0]["t"] == "09:30" and points[2]["t"] == "09:32",
              "时间格式化成 HH:MM", f"{points[0]['t']} … {points[-1]['t']}")

        # (100*1000) / 1000 = 100
        # (100*1000 + 110*2000) / 3000 = 320000/3000 = 106.6667
        # (+ 105*1000) / 4000 = 425000/4000 = 106.25
        check(abs(points[0]["avg"] - 100.0) < 1e-6, "第 1 点均价 100.00", str(points[0]["avg"]))
        check(abs(points[1]["avg"] - 106.6667) < 1e-3, "第 2 点均价 106.67", str(points[1]["avg"]))
        check(abs(points[2]["avg"] - 106.25) < 1e-6, "第 3 点均价 106.25", str(points[2]["avg"]))

        check(points[0]["volume"] == 1000.0 and points[1]["volume"] == 2000.0
              and points[2]["volume"] == 1000.0,
              "每分钟成交量取的是 Δ量（画量柱用）",
              str([p["volume"] for p in points]))
        check(points[2]["cum"] == 4000.0, "cum 是累计成交量", str(points[2]["cum"]))

        check(meta["pre_close"] == 221.30 and meta["open"] == 215.30
              and meta["high"] == 218.47 and meta["low"] == 212.85,
              "元信息从快照里取对位置（[4][5][33][34]）", str(meta))
        check(meta["name"] == "英伟达", "中文名取自 [1]", meta["name"])
        check(meta["date"] == "20261015", "日期取自 data.date", meta["date"])
    except Exception as exc:                                   # noqa: BLE001
        check(False, "VWAP 计算", f"抛异常了：{type(exc).__name__} {exc}")

    # ---------- 4. 脏行处理 ----------
    print("\n【4】_parse：0 价行与畸形行要跳过，不能污染均价")
    try:
        node = node_for("usNVDA", [
            "0929 0.000 0",          # 集合竞价前的 0 值行 → 丢
            "0930 100.00 1000",
            "garbage",               # 段数不够 → 丢
            "0931 abc 2000",         # 价格不是数字 → 丢
            "0932 100.00 2000",      # 这一分钟量 = 1000
        ])
        points, _ = intraday._parse(node, "NVDA")
        check(len(points) == 2, "只留下 2 个有效点", f"{len(points)} 个")
        check(abs(points[-1]["avg"] - 100.0) < 1e-6,
              "脏行不影响均价（100.00）", str(points[-1]["avg"]))
        check(points[-1]["volume"] == 1000.0,
              "Δ量按上一有效行的累计量算（2000-1000）", str(points[-1]["volume"]))
    except Exception as exc:                                   # noqa: BLE001
        check(False, "脏行处理", f"抛异常了：{type(exc).__name__} {exc}")

    # ---------- 5. 累计量回退 ----------
    print("\n【5】_parse：累计量倒退时（跨段/异常源）不产生负数成交量")
    try:
        node = node_for("usNVDA", ["0930 100.00 5000", "0931 100.00 1000"])
        points, _ = intraday._parse(node, "NVDA")
        check(points[1]["volume"] == 1000.0,
              "倒退时按「新一段」处理（dv = 当行累计量）", str(points[1]["volume"]))
        check(all(p["volume"] >= 0 for p in points), "没有负成交量")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "累计量倒退", f"抛异常了：{type(exc).__name__} {exc}")

    # ---------- 6. _ttl ----------
    print("\n【6】_ttl：交易时段 60 秒，休市 600 秒")
    orig_state = intraday.market_clock.market_state
    try:
        for state, want in (("pre", 60), ("open", 60), ("post", 60),
                            ("closed", 600), ("weekend", 600), ("unknown", 600)):
            intraday.market_clock.market_state = lambda s=state: {"state": s}
            got = intraday._ttl()
            check(got == want, f"state={state} → {want} 秒", f"实际 {got}")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "_ttl", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        intraday.market_clock.market_state = orig_state

    # ---------- 7. get_intraday 的缓存与错误分支 ----------
    print("\n【7】get_intraday：缓存命中/失效/取不到")
    orig_fetch_one = intraday._fetch_one
    calls = {"n": 0}
    try:
        intraday.drop_cache()

        def counting_fetch(t):
            calls["n"] += 1
            return node_for("usNVDA", full_rows(40))

        intraday._fetch_one = counting_fetch
        first = intraday.get_intraday("NVDA")
        check(first["ok"] and first["cached"] is False, "首次取数 cached=False")
        check(calls["n"] == 1, "首次真的取了一次", f"{calls['n']} 次")
        check(first["source"] == "tencent", "source 标 tencent", first["source"])
        check(len(first["points"]) == 40, "点都在", f"{len(first['points'])} 个")
        check(first["start"] == "09:30" and first["end"] == "10:09",
              "start/end 是首末点", f"{first['start']} → {first['end']}")
        check(abs(first["last_pct"] - ((100.0 - 221.30) / 221.30 * 100)) < 0.01,
              "last_pct 由末价与昨收算得", str(first["last_pct"]))
        check("北京时间" in (first.get("time_zone") or ""),
              "标明横轴时区是北京时间", str(first.get("time_zone")))
        check("不是官方字段" in (first.get("note") or ""),
              "note 里说明均价是自算值、不是官方字段")
        # 这句话以前是写死的「它是最近一个完整交易日的数据」，在「行数 ≥30」
        # 那个旧判据下凑巧对；判据放宽后当日也能画出来，写死的那句就变成谎话。
        # 所以断言的是「它跟着源站的日期走」，而不是某一句话。
        check(("当日" in first["note"]) or ("源站给的是" in first["note"]),
              "note 说明了画的是哪一天的线（不当写死的解释）",
              first["note"][-40:])

        second = intraday.get_intraday("NVDA")
        check(second["cached"] is True and calls["n"] == 1,
              "TTL 内第二次命中缓存、没有再联网", f"{calls['n']} 次")
        check(second["cache_age"] >= 0, "cache_age 有值", str(second["cache_age"]))

        # 人为把缓存时间改到很久以前 → 失效重取
        with intraday._LOCK:
            t, out = intraday._MEM["NVDA"]
            intraday._MEM["NVDA"] = (t - 99999, out)
        third = intraday.get_intraday("NVDA")
        check(third["cached"] is False and calls["n"] == 2,
              "过期后重新联网", f"{calls['n']} 次")

        intraday.drop_cache("NVDA")
        fourth = intraday.get_intraday("NVDA")
        check(fourth["cached"] is False and calls["n"] == 3, "drop_cache 后重新联网")

        # 取不到 → ok=False，且带上可读的原因
        intraday._fetch_one = lambda t: None
        intraday.drop_cache()
        bad = intraday.get_intraday("USBRK_B")
        check(bad["ok"] is False and "退化响应" in (bad.get("error") or ""),
              "取不到时 ok=False 且说明原因", str(bad.get("error")))

        # 全空 ticker
        none_t = intraday.get_intraday("")
        check(none_t["ok"] is False and "ticker" in (none_t.get("error") or ""),
              "空 ticker 直接返回 ok=False，不发请求")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "get_intraday 分支", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        intraday._fetch_one = orig_fetch_one
        intraday.drop_cache()

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
