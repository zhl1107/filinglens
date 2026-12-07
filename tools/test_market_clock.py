"""
交易时段判定 / 数据新鲜度的回归测试。

背景：这个模块的 bug 有个特点 —— 页面照样能开，数字照样有，只是**说法是错的**，
比直接崩掉更难发现。真实踩过的两个坑：

  1. `next_open_hint` 用「往后推过的日期」当基准去算差值，于是不管什么时候问，
     答案永远是「约 9 小时 30 分钟后开盘」。盘中实测本该是「约 23 小时 55 分」。
  2. open 状态的文案只写「每分钟刷新」，用户盯着不动的日 K 线，就认为数据是假的。
     实际上日 K 要等源站收盘后写入，文案必须说清这一点。

跑法（不需要启动服务、不需要联网）：
    ./.venv/Scripts/python.exe tools/test_market_clock.py
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import market_clock as mc  # noqa: E402

PASS = 0
FAIL = 0
TZ = mc.NY_TZ


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"✅ {label}" + (f"：{extra}" if extra else ""))
    else:
        FAIL += 1
        print(f"❌ {label}" + (f"：{extra}" if extra else ""))
    return ok


def ny(s: str) -> datetime:
    """把「美东墙上时间」造成 aware datetime。"""
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def parse_minutes(hint: str) -> int | None:
    """把「约 X 小时 Y 分钟后开盘 / 约 X 天后开盘」解析成分钟数。"""
    m = re.search(r"约\s*(\d+)\s*分钟后开盘", hint)
    if m:
        return int(m.group(1))
    m = re.search(r"约\s*(\d+)\s*小时\s*(\d+)\s*分钟后开盘", hint)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.search(r"约\s*(\d+)\s*天\s*(\d+)\s*小时(?:\s*(\d+)\s*分钟)?后开盘", hint)
    if m:
        return ((int(m.group(1)) * 24 + int(m.group(2))) * 60
                + int(m.group(3) or 0))
    if "即将开盘" in hint:
        return 0
    return None


def expected_next_open_minutes(at: datetime) -> int:
    """独立重算：下一个工作日的 09:30 减去「现在」。"""
    target = None
    for off in range(8):
        d = at + timedelta(days=off)
        if d.weekday() >= 5:
            continue
        cand = datetime.combine(d.date(), mc.OPEN, tzinfo=TZ)
        if cand > at:
            target = cand
            break
    assert target is not None
    return int((target - at).total_seconds() // 60)


def main() -> int:
    print("=" * 60)
    print(" 交易时段 / 数据新鲜度回归测试")
    print("=" * 60)

    if TZ is None:
        print("❌ 没有可用的时区库（zoneinfo + tzdata），无法测试")
        return 1

    # ---------- 1. 时段判定 ----------
    print("\n【1】各时段判定（含夏令时与冬令时）")
    cases = [
        ("2026-10-15 03:00", "closed", "已收盘"),      # 04:00 之前不算盘前
        ("2026-10-15 05:00", "pre", "盘前"),          # EDT 夏令时
        ("2026-10-15 09:35", "open", "交易中"),
        ("2026-10-15 17:00", "post", "盘后"),
        ("2026-10-15 21:29", "closed", "已收盘"),
        ("2026-10-18 12:00", "weekend", "周末休市"),   # 周日
        ("2027-01-14 09:35", "open", "交易中"),        # EST 冬令时
    ]
    for s, exp_state, exp_label in cases:
        st = mc.market_state(ny(s))
        check(st["state"] == exp_state and st["label"] == exp_label,
              f"{s} → {exp_label}", f"实际 {st['label']}({st['state']})")

    # 冬夏两季的时区名不同，说明是真在按 IANA 库算，没把北京时间写死
    sum_st = mc.market_state(ny("2026-10-15 09:35"))
    win_st = mc.market_state(ny("2027-01-14 09:35"))
    check(sum_st["ny_zone"] != win_st["ny_zone"],
          "夏令时/冬令时被区分开", f"{sum_st['ny_zone']} vs {win_st['ny_zone']}")

    # ---------- 2. 缓存 TTL 跟着时段走 ----------
    print("\n【2】行情缓存时长跟着时段走")
    for s, exp_ttl in [("2026-10-15 03:00", 1800), ("2026-10-15 05:00", 60),
                       ("2026-10-15 09:35", 60),
                       ("2026-10-15 17:00", 60), ("2026-10-15 21:29", 1800),
                       ("2026-10-18 12:00", 1800)]:
        ttl = mc.market_state(ny(s))["ttl_hint"]
        check(ttl == exp_ttl, f"{s} → {exp_ttl}s", f"实际 {ttl}s")

    # ---------- 3. next_open 必须从「现在」算起（回归） ----------
    print("\n【3】next_open 的差值基准必须是「现在」，不是推过的日期")
    for s in ["2026-10-15 03:00", "2026-10-15 05:00", "2026-10-15 09:35",
              "2026-10-15 17:00", "2026-10-15 21:29", "2026-10-16 09:28",
              "2026-10-17 10:00", "2026-10-18 12:00"]:
        at = ny(s)
        hint = mc.next_open_hint(at)
        got = parse_minutes(hint)
        want = expected_next_open_minutes(at)
        check(got is not None and abs(got - want) <= 1,
              f"{s} 距下次开盘 {want} 分钟", f"报的是「{hint}」")

    # 这条是最初那个 bug 的直球复现：盘中时它曾经恒定返回 570 分钟(9h30m)
    intraday = mc.next_open_hint(ny("2026-10-15 09:35"))
    check(parse_minutes(intraday) != 570,
          "盘中不再恒定报「约 9 小时 30 分」", f"实际「{intraday}」")

    # ---------- 4. 文案不能误导 ----------
    print("\n【4】文案要说清「日 K 什么时候才更新」")
    open_note = mc.market_state(ny("2026-10-15 09:35"))["note"]
    check("日 K" in open_note and ("收盘" in open_note or "源站" in open_note),
          "交易中说明了日 K 的更新时点", f"「{open_note}」")
    pre_note = mc.market_state(ny("2026-10-15 05:00"))["note"]
    check("上一个交易日" in pre_note, "盘前说明最后一根是上一交易日", f"「{pre_note}」")
    # 工作日晚上：交易早已结束，最后一根就是今天那根，不能说成「最近一个交易日」
    night_note = mc.market_state(ny("2026-10-15 21:29"))["note"]
    check("今日收盘" in night_note, "工作日晚上说明最后一根是今日收盘", f"「{night_note}」")

    # ---------- 5. 缺时区库时的降级 ----------
    print("\n【5】没有时区库时不能崩，要给出 unknown")
    saved = mc.NY_TZ
    try:
        mc.NY_TZ = None
        st = mc.market_state()
        check(st["state"] == "unknown" and st["ttl_hint"] == 300,
              "降级为 unknown 且给保守 TTL", f"{st['state']} ttl={st['ttl_hint']}")
        check(mc.next_open_hint() == "", "next_open 降级为空串，不抛异常")
    finally:
        mc.NY_TZ = saved

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
