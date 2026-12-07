# -*- coding: utf-8 -*-
"""
K 线周期层（`core/kline.py`）的单元测试 —— **全离线**。

为什么这一层必须钉住
------------------
周期换算错了不会报错，只会**画出一条看起来很像真的、但其实错的线**：

  · 45 分图挑到 30 分当基础粒度 → 45/30 除不尽，每根代表 30 分钟却标着 45 分；
  · 周线套日线的根数表去裁 → 「周线 1 年」被裁成 504 根 = 10 年；
  · 重采样时 open 取了「区间最后一根的开」 → 每根 K 线的实体位置全错，
    而且和 close 一配，画出来的阴阳线正好反过来（最难肉眼发现的一种错）。

所以这里钉四类性质：
  【1】周期解析：所有写法都要落到同一个键，认不出来要**回落 + 说明**，不能静默
  【2】基础粒度：必须整除（45→15 而不是 30），分钟数不足 5 的倍数要如实告知
  【3】重采样口径：开=首、收=末、高=max、低=min、量=求和，日期标签=区间最后一根
  【4】裁剪根数：周/月/季/年各用各的表，`max` 不裁

跑法（不联网、不需要服务）：
    ./.venv/Scripts/python.exe tools/test_kline.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import kline as K  # noqa: E402

PASS = 0
FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}" + (f"  ← {extra}" if extra else ""))
    return ok


def df_of(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["date", "open", "close", "high", "low", "volume"])


# =====================================================================
# 一、周期解析
# =====================================================================
print("\n【一】周期解析")

CASES = [
    ("d", "d", "day", "日K"),
    ("日K", "d", "day", "日K"),
    ("daily", "d", "day", "日K"),
    ("w", "w", "day", "周K"),
    ("周线", "w", "day", "周K"),
    ("m", "m", "day", "月K"),
    ("q", "q", "day", "季K"),
    ("y", "y", "day", "年K"),
    ("15m", "m15", "min", "15 分"),
    ("15分", "m15", "min", "15 分"),
    ("1h", "m60", "min", "60 分"),
    ("小时K", "m60", "min", "60 分"),
]
for raw, key, kind, label in CASES:
    sp = K.parse_tf(raw)
    check(sp["key"] == key and sp["kind"] == kind and sp["label"] == label,
          f"parse_tf({raw!r}) → {key} / {kind} / {label}",
          f"实际 {sp['key']} / {sp['kind']} / {sp['label']}")

# 空值与乱写：必须回落日线，并且**带说明**
sp = K.parse_tf("")
check(sp["key"] == "d" and sp["warn"] == "", "空串 → 日线，不报警")
sp = K.parse_tf("weird")
check(sp["key"] == "d" and "weird" in sp["warn"], "不认识的周期 → 回落日线并说明原因",
      sp["warn"])

# 自定义：N 日
sp = K.parse_tf("c3d")
check(sp["key"] == "c3d" and sp["n"] == 3 and sp["bucket"] == "ndays"
      and sp["label"] == "3 日", "c3d → 3 日 / ndays", str(sp))
sp = K.parse_tf("c1d")
check(sp["bucket"] == "d", "c1d → 退化成普通日线（不按 ndays 分组）", str(sp))

# 自定义：N 分钟，必须落 5 的整数倍
sp = K.parse_tf("c45m")
check(sp["key"] == "c45m" and sp["base"] == 15 and sp["n"] == 3,
      "c45m → 基础 15 分 × 3", str(sp))
sp = K.parse_tf("c7m")
check(sp["key"] == "c5m" and sp["warn"] != "", "c7m → 落到 5 分并如实告知", str(sp))
sp = K.parse_tf("c90m")
check(sp["base"] == 30 and sp["n"] == 3, "c90m → 基础 30 分 × 3", str(sp))
sp = K.parse_tf("c120m")
check(sp["base"] == 60 and sp["n"] == 2, "c120m → 基础 60 分 × 2", str(sp))

# 边界：N 太大会被夹住，不能返回一个荒谬的倍数
sp = K.parse_tf("c9999d")
check(sp["n"] <= 400, "超大日数被夹到 400 以内", str(sp["n"]))


# =====================================================================
# 二、基础粒度必须整除
# =====================================================================
print("\n【二】分钟基础粒度")

# 只在「5 的整数倍」上要求整除 —— 上游 `parse_tf` 会先把分钟数 snap 到 5 的倍数，
# 所以 `_pick_base` 的输入域就是 5 的倍数；7 这种原始值轮不到它，另测。
for n, want in [(5, 5), (15, 15), (30, 30), (45, 15), (60, 60),
                (90, 30), (120, 60), (180, 60), (25, 5)]:
    got = K._pick_base(n)
    check(got == want and n % got == 0, f"_pick_base({n}) = {want}（且整除）", f"实际 {got}")

# 非 5 倍数：只要不超过它、且仍是个能用的粒度就行
check(K._pick_base(7) <= 7, "_pick_base(7) 不超过 7", str(K._pick_base(7)))

# 60 只能整除 60/30/15/5；45 若挑 30 就除不尽 —— 这条就是为它写的
check(45 % K._pick_base(45) == 0, "45 分的基础粒度必须整除 45",
      f"挑到 {K._pick_base(45)}")


# =====================================================================
# 三、重采样口径
# =====================================================================
print("\n【三】日线重采样（周 / 月 / 季 / 年 / N 日）")

# 一周五个交易日：2026-10-12(一) ~ 10-16(五)
week = df_of([
    ("2026-10-12", 100.0, 101.0, 102.0, 99.0, 10),
    ("2026-10-13", 101.0, 103.0, 104.0, 100.0, 20),
    ("2026-10-14", 103.0, 99.0, 105.0, 98.0, 30),
    ("2026-10-15", 99.0, 100.0, 101.0, 97.0, 40),
    ("2026-10-16", 100.0, 102.0, 103.0, 99.5, 50),
])
wk = K.resample(week, "w")
check(len(wk) == 1, "一周五根合成一根", f"实际 {len(wk)} 根")
r = wk.iloc[0]
check(r["open"] == 100.0, "开 = 区间第一根的开", str(r["open"]))
check(r["close"] == 102.0, "收 = 区间最后一根的收", str(r["close"]))
check(r["high"] == 105.0, "高 = 区间最高", str(r["high"]))
check(r["low"] == 97.0, "低 = 区间最低", str(r["low"]))
check(r["volume"] == 150.0, "量 = 区间求和", str(r["volume"]))
check(r["date"] == "2026-10-16", "日期标签 = 区间最后一根（周五）", str(r["date"]))

# 跨 ISO 周：12-31 与 01-01 属于不同的 ISO 周，必须分成两根
跨年 = df_of([
    ("2026-12-30", 10.0, 11.0, 12.0, 9.0, 1),
    ("2026-12-31", 11.0, 12.0, 13.0, 10.0, 1),
    ("2027-01-04", 12.0, 13.0, 14.0, 11.0, 1),
])
cross = K.resample(跨年, "w")
check(len(cross) == 2, "跨年相邻交易日按 ISO 周分成两根", f"实际 {len(cross)} 根")
check(cross.iloc[0]["date"] == "2026-12-31" and cross.iloc[1]["date"] == "2027-01-04",
      "跨年两周的日期标签各自正确", str(list(cross["date"])))

# 月 / 季 / 年
两月 = df_of([
    ("2026-01-30", 1.0, 2.0, 3.0, 0.5, 1),
    ("2026-02-02", 2.0, 3.0, 4.0, 1.5, 1),
    ("2026-03-31", 3.0, 4.0, 5.0, 2.5, 1),
])
mo = K.resample(两月, "m")
check(len(mo) == 3 and list(mo["date"]) == ["2026-01-30", "2026-02-02", "2026-03-31"],
      "月线按自然月分桶（1/2/3 月各一根），标签取该月最后一个交易日",
      str(list(mo["date"])))
qq = K.resample(两月, "q")
check(len(qq) == 1 and list(qq["date"]) == ["2026-03-31"],
      "季线 1/2/3 月同属 Q1 → 合成一根，标签取季度末那根",
      str(list(qq["date"])))
yy = K.resample(两月, "y")
check(len(yy) == 1, "年线三年内同一年合成一根", str(len(yy)))

# 3 日线：按**行数**分组，不按自然日
five = df_of([(f"2026-10-{12+i}", 10.0 + i, 11.0 + i, 12.0 + i, 9.0 + i, 1) for i in range(5)])
d3 = K.resample(five, "ndays", 3)
check(len(d3) == 2, "5 根按 3 根一组 → 2 组", str(len(d3)))
check(d3.iloc[0]["open"] == 10.0 and d3.iloc[0]["close"] == 13.0,
      "3 日线的第一组覆盖前 3 根", f"{d3.iloc[0]['open']}→{d3.iloc[0]['close']}")
check(d3.iloc[1]["close"] == 15.0, "最后一组不足 3 根也要成一根（收=第 5 根的收）",
      str(d3.iloc[1]["close"]))

# 空表不能炸
check(K.resample(df_of([]), "w").empty, "空表重采样返回空表而不是抛异常")

# 同一根不能既当开又当收：单根区间必须原样返回
one = K.resample(df_of([("2026-10-16", 5.0, 6.0, 7.0, 4.0, 9)]), "w")
check(one.iloc[0]["open"] == 5.0 and one.iloc[0]["close"] == 6.0,
      "单根区间原样保留开收")


# =====================================================================
# 四、裁剪根数
# =====================================================================
print("\n【四】区间裁剪")

# 关键回归：周线绝不能套日线的根数表（252 根/年）
check(K._clip_bars("1y", "w") == 53, "周线 1 年 = 53 根", str(K._clip_bars("1y", "w")))
check(K._clip_bars("2y", "w") == 105, "周线 2 年 = 105 根", str(K._clip_bars("2y", "w")))
check(K._clip_bars("2y", "m") == 25, "月线 2 年 = 25 根", str(K._clip_bars("2y", "m")))
check(K._clip_bars("2y", "q") == 9, "季线 2 年 = 9 根", str(K._clip_bars("2y", "q")))
check(K._clip_bars("2y", "y") == 3, "年线 2 年 = 3 根", str(K._clip_bars("2y", "y")))
check(K._clip_bars("max", "w") is None, "「全部」不裁")
check(K._clip_bars("2y", "ndays", 3) == 169, "3 日线 2 年 ≈ 169 根",
      str(K._clip_bars("2y", "ndays", 3)))
check(K._clip_bars("1m", "w") >= 4, "周线 1 个月至少给 4 根（不然图是空的）",
      str(K._clip_bars("1m", "w")))

# 各周期根数必须随区间单调增，否则「切到更长的区间反而更短」很荒谬
for b in ("w", "m", "q", "y"):
    seq = [K._clip_bars(p, b) for p in ("1m", "3m", "6m", "1y", "2y", "3y", "5y", "10y")]
    check(all(x <= y for x, y in zip(seq, seq[1:])), f"{b} 线的根数随区间单调不减", str(seq))


# =====================================================================
# 五、分钟线 JSONP 解析
# =====================================================================
print("\n【五】分钟线解析")

BODY = ('/*<script>location.href="//sina.com";</script>*/ x=([{"d":"2026-10-16 15:30:00",'
        '"o":"214.10","h":"214.90","l":"213.80","c":"214.55","v":"120000","a":"25700000"},'
        '{"d":"2026-10-16 15:45:00","o":"214.55","h":"215.00","l":"214.30",'
        '"c":"214.80","v":"90000","a":"19300000"}]);')
rows = K._parse_min_k(BODY)
check(len(rows) == 2, "JSONP 里抠出 2 根", str(len(rows)))
check(rows[0]["open"] == 214.10 and rows[0]["close"] == 214.55,
      "字段 o/c 落到 open/close", str(rows[0]))
check(rows[0]["date"] == "2026-10-16 15:30:00", "时间戳原样保留（美东，不换算）",
      rows[0]["date"])
check([r["date"] for r in rows] == sorted(r["date"] for r in rows), "保持接口给的正序")

check(K._parse_min_k("") == [], "空响应返回空列表")
check(K._parse_min_k("x=();") == [], "空数组不抛异常")
check(K._parse_min_k('x=([{"d":"x","o":"abc"}])') == [], "坏字段逐条跳过，不整批丢弃")

# 半坏的数据：好的那根要留下
半坏 = ('x=([{"d":"2026-10-16 15:30:00","o":"1","h":"2","l":"0.5","c":"1.5","v":"10"},'
        '{"d":"2026-10-16 15:45:00","o":"bad","h":"2","l":"0.5","c":"1.5","v":"10"}]);')
check(len(K._parse_min_k(半坏)) == 1, "一根坏数据不影响另一根")


# =====================================================================
print("\n" + "=" * 56)
# 这一行必须带「结论：」前缀 —— `tools/test_all.py` 靠它汇总，格式不对会被算成 0/1
print(f"  结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 56)
sys.exit(1 if FAIL else 0)
