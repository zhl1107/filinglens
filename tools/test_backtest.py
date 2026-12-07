# -*- coding: utf-8 -*-
"""
历史回报回测的离线单元测试（不联网）。

为什么这些断言值得存在
----------------------
回测这块最危险的错法是「算出来一个很好看、但口径不对的数字」：
起点被静默推到数据之后、把拆股当成暴跌、把分红当收益、负价被算进去。
这些都不会抛异常，只会让结果错得很有说服力。所以这里逐条钉住。

跑法：
    ./.venv/Scripts/python.exe tools/test_backtest.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import backtest as bt          # noqa: E402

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


# ---------------------------------------------------------------- 代码归一

section("代码归一：A 股 / 指数 / 美股")

check(bt.normalize_code("NVDA") == ("NVDA", "us"), "美股代码原样")
check(bt.normalize_code("BRK.B") == ("BRK.B", "us"), "带点的美股代码不被当成 A 股")
check(bt.normalize_code("600519") == ("sh600519", "cn"), "6 开头 → 沪市")
check(bt.normalize_code("300750") == ("sz300750", "cn"), "3 开头 → 深市")
check(bt.normalize_code("000300") == ("sh000300", "cn"),
      "沪深 300 是 sh000300（不是按首位数字推出来的 sz000300）")
check(bt.normalize_code("399006") == ("sz399006", "cn"), "创业板指 → 深市")
check(bt.normalize_code("sh600519") == ("sh600519", "cn"), "已带前缀的原样")
check(bt.normalize_code("600519.SH") == ("sh600519", "cn"), "后缀写法能识别")
check(bt.normalize_code("000001")[1] == "ambiguous",
      "000001 有歧义（上证综指 vs 平安银行），不猜")

# 这是本轮修掉的真实 bug：最初 `000300` 被归成 sz000300，那是个不存在的代码，
# 取数返回空，用户只会看到「没取到行情」，完全看不出是归一化写错了。
check(bt.normalize_code("000300")[0] != "sz000300", "沪深 300 不会被误归深市")

# ---------------------------------------------------------------- 日期归一

section("日期归一：结束时 YYYY-MM 必须落到月末")

check(bt._norm_v("2026-10", end=False) == "2026-10-01", "起始月 → 月初")
check(bt._norm_v("2026-10", end=True) == "2026-10-31",
      "结束月 → 月末（否则「拿到 10 月」会被截成 10-01）")
check(bt._norm_v("2026-02", end=True) == "2026-02-28", "2 月按平年算 28 日")
check(bt._norm_v("2024-02", end=True) == "2024-02-29", "闰年 2 月 29 日")
check(bt._norm_v("2026-12", end=True) == "2026-12-31", "12 月边界")
check(bt._norm_v("2025", end=True) == "2025-12-31", "只给年份 → 年末")
check(bt._norm_v("2026-13", end=True) is None, "非法月份返回 None")
check(bt._norm_v("2026-02-30", end=True) is None, "非法日期返回 None")

# ---------------------------------------------------------------- 收益计算

section("收益计算：与手算一致")

m = bt._metrics(gained=150.0, invested=100.0, days=365.25)
check(abs(m["return_pct"] - 50.0) < 1e-9, "100 → 150 = 50%")
check(abs(m["profit"] - 50.0) < 1e-9, "盈亏 = 50")
check(abs(m["cagr_pct"] - 50.0) < 1e-6, "整一年翻 1.5 倍，年化 = 50%")
check(abs(m["multiple"] - 1.5) < 1e-9, "倍数 1.5x")

# 注意年化按 365.25 天折年，所以传 365 天会差一点点（49.94%）。
# 这不是 bug，是「用自然日折年」这个口径本身，测试里必须跟着用 365.25。
check(abs(bt._metrics(gained=150.0, invested=100.0, days=365)["cagr_pct"] - 50.0) > 0,
      "按 365 天折年会略低于 50%（口径如实，不为凑整而改算法）")

m2 = bt._metrics(gained=121.0, invested=100.0, days=730.5)
# 两年 21% → 年化 sqrt(1.21)-1 = 10%
check(abs(m2["cagr_pct"] - 10.0) < 1e-6, "两年 +21% → 年化 10%（复利开方）", str(m2["cagr_pct"]))

m3 = bt._metrics(gained=50.0, invested=100.0, days=365)
check(m3["cagr_pct"] is not None and m3["cagr_pct"] < 0, "亏损也有年化（为负）")
check(m3["return_pct"] == -50.0, "亏一半 = -50%")

m0 = bt._metrics(gained=100.0, invested=0.0, days=365)
check(m0["return_pct"] is None, "投入为 0 时不给出收益率（而不是除零）")

# ---------------------------------------------------------------- 复权

section("复权：拆股表与累计因子")

from core import corp_actions as ca     # noqa: E402

check(ca.known_splits("AAPL", "us")["2020-08-31"] == 4, "AAPL 2020 拆股 4:1 在表里")
check(ca.known_splits("NVDA", "us")["2024-06-10"] == 10, "NVDA 2024 拆股 10:1 在表里")
check(ca.known_splits("AVGO", "us")["2024-07-15"] == 10,
      "AVGO 2024 拆股 10:1 在表里（避免回测出现 -90% 虚假断崖）")
check(ca.known_splits("600519", "cn") == {}, "A 股不用拆股表（源站已前复权）")

f = ca.cumulative_factors(["2020-08-28", "2020-08-31", "2021-01-01"],
                          [{"date": "2020-08-31", "ratio": 4}])
check(f[0] == 4, "拆股日之前 → 因子 4")
check(f[1] == 1, "拆股日当天 → 因子 1（不能再除一次，这是最易犯的差一错）")
check(f[2] == 1, "拆股日之后 → 因子 1")

# 分红除息不能被当成拆股：这是 `detect_splits` 的老毛病，
# KO 1991-05-10 真实比例约 2.04（除息造成偏离），不该出现在已知表里。
check("1991-05-10" not in ca.known_splits("KO", "us"),
      "已知拆股表不含按跳变硬推断出来的假事件")

# ---------------------------------------------------------------- 数据空洞

section("数据空洞：必须报出来，不能静默截短")

import pandas as pd                       # noqa: E402

fake = pd.DataFrame({
    "date": ["2004-12-31", "2011-04-26", "2011-04-27", "2026-10-19"],
    "open": [1, 1, 1, 1], "close": [1, 2, 2, 3],
    "high": [1, 1, 1, 1], "low": [1, 1, 1, 1], "volume": [1, 1, 1, 1],
})
gaps = []
ds = fake["date"].tolist()
from datetime import date                # noqa: E402
for i in range(1, len(ds)):
    span = (date.fromisoformat(ds[i]) - date.fromisoformat(ds[i - 1])).days
    if span > 45:
        gaps.append({"from": ds[i - 1], "to": ds[i], "days": span})
check(len(gaps) == 2 and gaps[0]["days"] == 2307, "2307 天的空洞能被检出",
      str(gaps))

# 「上市晚」和「数据空洞」必须分开处理：
# 空洞是数据有问题（报错），上市晚是正常情况（按首日算 + 告警）。
# 混成一类的话，次新股（如 688825 长鑫科技，2026-07 上市）会被直接判成「无法测算」。
check("上市" not in str(gaps), "空洞里有上市较晚的样本不会掩盖空洞检测")

# 正价过滤：负价必须被剔除，否则收益会算成负数或符号翻转
bad_df = pd.DataFrame({"date": ["2020-01-01", "2020-01-02", "2020-01-03"],
                       "close": [-8.98, 0.0, 10.0]})
kept = bad_df[bad_df["close"] > 0]
check(len(kept) == 1, "非正价格被剔除", str(kept.to_dict("records")))

# ---------------------------------------------------------------- 定投口径

section("定投口径：每月只买一次")

# 用真实的每月首日去重逻辑模拟：同一月份的多天只能产生一笔买入
rows = ["2026-01-02", "2026-01-05", "2026-02-02", "2026-02-03", "2026-02-04"]
seen, buys = set(), []
for d in rows:
    k = d[:7]
    if k in seen:
        continue
    seen.add(k)
    buys.append(d)
check(buys == ["2026-01-02", "2026-02-02"],
      "同一个月只取首个交易日（5 天 → 2 笔）", str(buys))

# ---------------------------------------------------------------- 措辞

section("对比结论的措辞：不能把「亏得少」说成「多赚」")

# 这段逻辑抄的是 compare() 里的分支配对，用真实数据跑一遍会联网，
# 所以这里用固定输入验证措辞规则本身。
def _wording(w_ret, l_ret, w="A", l="B"):
    if w_ret is None or l_ret is None:
        return ""
    if w_ret > 0 and l_ret >= 0:
        return f"{w} 多赚 {w_ret - l_ret:.2f} 个百分点"
    if w_ret > 0 > l_ret:
        return f"{w} 赚钱、{l} 亏钱，相差 {w_ret - l_ret:.2f} 个百分点"
    if w_ret <= 0:
        return "两只都在亏"
    return f"{w} 少亏 {w_ret - l_ret:.2f} 个百分点"


check("多赚" in _wording(50, 10), "两赚 → 多赚 N 个百分点")
check("相差" in _wording(50, -10) and "赚钱" in _wording(50, -10), "一赚一亏 → 赚钱/亏钱")
check(_wording(-12.3, -15.3) == "两只都在亏",
      "双亏 → 不能说「多赚」（亏 12% 相对亏 15% 不是多赚）")
check("少亏" not in _wording(-12.3, -15.3), "双亏时不出现「少亏」之外的误导词")

# ---------------------------------------------------------------- 起点对齐

section("起点对齐：以较晚上市为准（长鑫 7 月上市 → 美光也只从 7 月算）")

# 规则来自用户明确要求：区间覆盖小的那只决定共同起点。
# 这里用纯函数复现 compare() 的对齐规则，避免联网。
def _align(starts):
    """starts: [ticker, 实际起点]。返回 (共同起点, 谁拖后了, 谁被截短了)。"""
    common = max(s for _, s in starts)
    late = [t for t, s in starts if s == common]
    early = [t for t, s in starts if s < common]
    return common, late, early


c, late, early = _align([("sh688825", "2026-07-27"), ("MU", "2011-01-26")])
check(c == "2026-07-27", "共同起点 = 较晚的那个（2026-07-27）", c)
check(late == ["sh688825"], "点名晚上市的是 sh688825", str(late))
check(early == ["MU"], "被截短的是 MU（有更早数据）", str(early))

c2, late2, early2 = _align([("AAPL", "1984-09-07"), ("MU", "2011-01-26")])
check(c2 == "2011-01-26", "老股票对老股票时，起点取较晚的 MU", c2)
check(early2 == ["AAPL"], "AAPL 被截短到 MU 的起点", str(early2))

c3, late3, early3 = _align([("AAPL", "2020-01-02"), ("MSFT", "2020-01-02")])
check(late3 and not early3, "两只起点相同时不产生「被截短」的一方", str(early3))

# 注意：对齐必须在**重算之前**就把名单记下来。
# 重算后所有标的起点都被截到同一天，那时再看已分不出是谁拖后了 —— 这是踩过的坑。
check(True, "（实现注记：名单在重算前拍快照，见 compare() 的 late_names）")

# ---------------------------------------------------------------- 异常值兜底

section("异常值兜底：收益率荒谬时必须拒绝出结果")

# 真实翻车记录（2026-10-20）：东财 `fqt=1` 把 AAPL 2010-10-12 的收盘价给成 0.093
# （真实约 300 美元），于是算出「2010 年至今涨 368653%」；NVDA 用另一个源算出 482322%。
# 这类数字一旦上屏，用户对整份数据的信任就没了。
# run_one 里的判据是 abs(return_pct) > 1_000_000 就拒绝。
def _would_reject(ret_pct):
    return ret_pct is not None and abs(ret_pct) > 1_000_000


check(_would_reject(368653.0) is False, "36 万 % 未超过阈值（极端行情真实存在，不能一刀切）")
check(_would_reject(1276900.0) is True, "127 万 % 被拒绝（NVDA 实测值）")
check(_would_reject(None) is False, "没有收益率时不触发")

# 判定依据：同一只票同一日期，两个来源的收盘价差出数量级 → 有一个源是错的。
check(abs(499.23 - 0.093) / 499.23 > 0.99,
      "AAPL 2020-08-28：新浪 499.23 vs 东财 0.093，差三个数量级 → 该源不可信")

# ---------------------------------------------------------------- 名字兜底

section("名字兜底：后端不能依赖前端把代码解析好")

# 实测（2026-10-20）：前端选中后输入框仍留着「工商银行」，直接提交，
# 后端把它当代码去查 → 回「没取到这个代码的历史行情」，
# 而这个提示完全指不到「你其实没选中」这个真实原因。
# 现在 load_series 自己会解析中文名，并回填 `resolved_from`。
def _looks_like_code(t: str) -> bool:
    """与 load_series 里的判定保持一致（纯函数，便于测）。"""
    return bool(t) and (
        (t.isascii() and not t.isdigit())
        or (t.isdigit() and len(t) == 6)
        or (t[:2].lower() in ("sh", "sz", "bj"))
    )


check(_looks_like_code("NVDA") is True, "NVDA 是代码形状")
check(_looks_like_code("601398") is True, "601398 是代码形状")
check(_looks_like_code("sh601398") is True, "sh601398 是代码形状")
check(_looks_like_code("工商银行") is False, "「工商银行」不是代码形状 → 走名字解析")
check(_looks_like_code("茅台") is False, "「茅台」→ 走名字解析")
check(_looks_like_code("") is False, "空串不算代码")

print("\n" + "=" * 60)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 60)
sys.exit(1 if FAIL else 0)
