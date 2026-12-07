"""
延长时段（盘前 / 盘后）报价解析的回归测试。

这个文件是为一个真实事故写的 —— 用户的原话是：

    「我感觉现在的股价还不是实时的……我一直看着股价，都不会变，
      一直都是一个数，百分比都没变」

数据源其实一直在动（同一分钟内 NVDA 的延长时段价从 218.05 → 218.18 →
218.10 连续变过三次），是**解析错位**把盘前价整块丢掉了：

  · 新浪的 `[15..18]` 看着像「盘前价 / 涨跌幅 / 涨跌额 / 时间」，
    上一轮就把它们当成了盘前块 —— 实测这四个位置**恒为 `'0.00'`**；
  · 于是盘前时段 `q["pre"]` 永远是 None，`_pick_session()` 一路回退到
    regular，页面上写死的就成了**上一交易日的常规收盘价**。

本文件把「盘前必须拿到盘前价」这件事锁死，并且专门盯住下面两点：
  1. `[15..18]` 里的任何数字都不许出现在解析结果里（防止有人再加回那个分支）
  2. 延长时段的涨跌基准必须是 `[1] last`，不是 `[26] preclose`
     （用错基准 → 自洽验算不过 → 整块被丢 → 又回到「价格不动」）

跑法（不需要启动服务，只有最后一节会联网）：
    ./.venv/Scripts/python.exe tools/test_extended_quote.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import market_clock, quotes  # noqa: E402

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


def body(fields: list[str]) -> str:
    """拼成新浪原文的样子。"""
    return 'var hq_str_gb_test="' + ",".join(fields) + '";\n'


def base_fields() -> list[str]:
    """
    36 个字段的骨架。数值全部来自 2026-10-16 盘前对 NVDA 的真实抓包
    （tools/probe_ext_base.py 的输出），不是编的。
    """
    f = ["0"] * 36
    f[0] = "NVIDIA"                              # 名称（会过时，不参与判定）
    f[1] = "217.2300"                            # last = 10/15 常规收盘
    f[2] = "-1.84"
    f[3] = "2026-10-16 16:22:19"                 # 北京时间
    f[4] = "-4.0700"
    f[5], f[6], f[7] = "219.00", "0.00", "213.00"
    f[8], f[9] = "260.00", "86.62"
    f[10], f[11] = "180000000", "0"
    f[12], f[13], f[14] = "5300000000000", "48.51", "1"
    # f[15..18]：这个接口把它们**恒置为 0.00**，见文件头
    for i in range(15, 19):
        f[i] = "0.00"
    f[19], f[20] = "5200000000000", "0"
    f[21] = "218.1037"                           # 延长时段价
    f[22] = "0.40"                               # 延长时段涨跌幅 %
    f[23] = "0.87"                               # 延长时段涨跌额（基准同下）
    f[24] = "Oct 16 04:22AM EDT"                 # ← 盘前靠这个 AM
    f[25] = "Oct 15 04:00PM EDT"                 # 最近一次常规收盘时刻
    f[26] = "221.3000"                           # 再往前一次的常规收盘
    f[27] = "556841"                             # 延长时段成交量
    f[28], f[29] = "1", "2026"
    f[30] = "39800000000"
    return f


# =====================================================================
print("=" * 62)
print(" 延长时段报价解析回归测试")
print("=" * 62)

# ---------- 1. 时刻 → 会话 ----------
print("\n【1】靠报价自己的 AM / PM 判断是盘前还是盘后")
check(quotes._ext_session("Oct 16 04:22AM EDT") == "pre", "04:22AM → 盘前")
check(quotes._ext_session("Oct 15 07:59PM EDT") == "post", "07:59PM → 盘后")
check(quotes._ext_session("Oct 16 09:29AM EST") == "pre", "冬令时 EST 也认")
check(quotes._ext_session("") is None, "空字符串 → 认不出")
check(quotes._ext_session("0.00") is None, "占位 0.00 → 认不出")
check(quotes._ext_session("2026-10-16 16:22:19") is None, "北京时间格式 → 认不出（不是延长时段时刻）")
check(quotes._looks_like_time("Oct 16 04:22AM EDT") is True, "_looks_like_time 同步生效")

# ---------- 2. 盘前 ----------
print("\n【2】盘前：必须解析出 pre，且 post 必须是空的")
pre_body = body(base_fields())
q = quotes._parse_sina_quote(pre_body)
check(q is not None, "整体解析成功")
pre = (q or {}).get("pre")
check(pre is not None, "pre 块存在（这正是上一轮丢掉的那块）",
      str(pre))
if pre:
    check(pre["session"] == "pre", "标成盘前", pre["session"])
    check(abs(pre["price"] - 218.1037) < 1e-6, "盘前价取自 [21]", str(pre["price"]))
    check(abs(pre["change_pct"] - 0.40) < 1e-6, "盘前涨跌幅取自 [22]", str(pre["change_pct"]))
    check(abs((pre["base"] or 0) - 217.23) < 1e-6,
          "涨跌基准是 [1] last（最近一次常规收盘），不是 [26] preclose",
          f"base={pre['base']}")
    check(pre["price"] != q["last"],
          "★ 盘前价 ≠ 上一日常规收盘价（用户报障的正是这两者被写成了同一个数）",
          f"盘前 {pre['price']} / 收盘 {q['last']}")
    check(pre["volume"] == 556841, "带上了延长时段成交量", str(pre["volume"]))
check((q or {}).get("post") is None, "同一时刻 post 是空的（一个块只能属于一段）")

# ---------- 3. 盘后 ----------
print("\n【3】盘后：同一个字段块，改成 PM 就认成盘后")
f = base_fields()
f[21], f[22], f[23] = "218.5000", "0.58", "1.27"
f[24] = "Oct 15 07:59PM EDT"
q2 = quotes._parse_sina_quote(body(f))
check(q2 is not None and q2.get("post") is not None, "post 块存在", str((q2 or {}).get("post")))
if q2 and q2.get("post"):
    check(q2["post"]["session"] == "post", "标成盘后")
    check(q2.get("pre") is None, "此时 pre 是空的")
    check(abs(q2["post"]["base"] - 217.23) < 1e-6, "盘后涨跌基准同样是 last",
          str(q2["post"]["base"]))

# ---------- 4. 基准用错就会整块被丢 ----------
print("\n【4】基准只能用 last —— 用 preclose 会导致盘前价整块消失")
wrong = quotes._ext_block("pre", 218.1037, 0.40, 0.87, "Oct 16 04:22AM EDT", 221.30)
right = quotes._ext_block("pre", 218.1037, 0.40, 0.87, "Oct 16 04:22AM EDT", 217.23)
check(wrong is None, "拿 preclose 当基准 → 自洽验算不过 → 返回 None（这就是事故成因）")
check(right is not None, "拿 last 当基准 → 通过")
# 这条比对故意用"如果按 preclose 算，涨跌幅会是多少"，把量级差记在测试里
gap = (218.1037 - 221.30) / 221.30 * 100
check(abs(gap - (-1.444)) < 0.01,
      "用错基准的偏差量级可查（-1.44%，而源站给的是 +0.40%）", f"{gap:.3f}%")

# ---------- 5. [15..18] 里的数字不许漏出来 ----------
print("\n【5】[15..18] 是死字段：里面的任何数字都不许出现在结果里")
f = base_fields()
# 故意塞成"看起来很像盘前价"的一坨，看它会不会漏进来
f[15], f[16], f[17], f[18] = "999.99", "88.88", "77.77", "Oct 16 04:22AM EDT"
q3 = quotes._parse_sina_quote(body(f)) or {}
leaked = []
for v in ("999.99", "88.88", "77.77"):
    if v in repr(q3):
        leaked.append(v)
check(not leaked, "死字段的数字一个都没漏进结果", f"漏出 {leaked}" if leaked else "干净")
check((q3.get("pre") or {}).get("price") == 218.1037,
      "盘前价仍然是 [21] 那个真值，没被 [15] 顶掉", str((q3.get("pre") or {}).get("price")))
check(not hasattr(quotes, "_Q_PRE"),
      "quotes 模块里不再有 _Q_PRE 这组常量（留着名字=留着再踩一次的路径）")

# ---------- 6. 错位防线仍然有效 ----------
print("\n【6】错位防线：数字对不上就整块不要，宁可不显示")
f = base_fields()
f[22] = "12.34"                    # 涨跌幅和价、基准算不通
q4 = quotes._parse_sina_quote(body(f))
check((q4 or {}).get("pre") is None, "涨跌幅不自洽 → 盘前块被丢弃")

f = base_fields()
f[23] = "99.00"                    # 涨跌额对不上
q5 = quotes._parse_sina_quote(body(f))
check((q5 or {}).get("pre") is None, "涨跌额不自洽 → 盘前块被丢弃")

f = base_fields()
f[1] = "300.00"                    # 常规时段三者就对不上（preclose 221.3 / amt -4.07）
q6 = quotes._parse_sina_quote(body(f))
check(q6 is None, "常规时段不自洽 → 整条报价都不要")

f = base_fields()
f[24] = "0.00"
q7 = quotes._parse_sina_quote(body(f))
check(q7 is not None and q7.get("pre") is None and q7.get("post") is None,
      "延长时段时刻是占位值时，两段都不给（而不是硬塞一个）")

# ---------- 7. _pick_session 的回退规则 ----------
print("\n【7】_pick_session：时段 + 「这一段真的有数据」两个条件都要满足")
real_state = market_clock.market_state


def fake_state(name: str):
    def _f(*_a, **_kw):
        return {"state": name, "label": name, "ttl_hint": 60, "note": ""}
    return _f


try:
    market_clock.market_state = fake_state("pre")
    check(quotes._pick_session({"pre": {"price": 1}, "post": None}) == "pre",
          "盘前 + 有盘前块 → 展示盘前")
    check(quotes._pick_session({"pre": None, "post": None}) == "regular",
          "盘前但没拿到盘前块 → 退回常规（而不是崩或者乱指）")

    market_clock.market_state = fake_state("post")
    check(quotes._pick_session({"pre": None, "post": {"price": 1}}) == "post",
          "盘后 + 有盘后块 → 展示盘后")

    market_clock.market_state = fake_state("closed")
    check(quotes._pick_session({"pre": None, "post": {"price": 1}}) == "post",
          "已收盘仍把最后一段延长时段摆出来")
    check(quotes._pick_session({"pre": {"price": 1}, "post": None}) == "regular",
          "已收盘时不会误用盘前块")

    market_clock.market_state = fake_state("open")
    check(quotes._pick_session({"pre": {"price": 1}, "post": {"price": 2}}) == "regular",
          "盘中一律看常规价（last 此刻就是实时价）")
finally:
    market_clock.market_state = real_state

# ---------- 8. 真源联调（可选：需要联网） ----------
print("\n【8】真源联调（联网；拿不到就跳过，不算失败）")
state = market_clock.market_state().get("state")
print(f"   当前美股状态：{state}（{market_clock.market_state().get('label')}）")
try:
    live = quotes.get_extended_quote("NVDA", use_cache=False)
    if live.get("error"):
        print(f"   （跳过：{live['error']}）")
    else:
        block = live.get("pre") or live.get("post") or {}
        print(f"   last={live.get('last')} session={live.get('session')} "
              f"block={block.get('session')} @{block.get('price')} "
              f"({block.get('change_pct')}%) {block.get('time')}")
        if state == "pre":
            check(live.get("session") == "pre", "盘前时段 session 就是 pre",
                  str(live.get("session")))
            check(block.get("session") == "pre", "拿到的延长时段块确实是盘前块")
            check(block.get("price") != live.get("last"),
                  "★ 真源上盘前价也 ≠ 上一日常规收盘价",
                  f"{block.get('price')} vs {live.get('last')}")
            check(block.get("time") and "AM" in block["time"],
                  "块上的时刻是上午（和盘前这个判断自洽）", str(block.get("time")))
        elif state == "post":
            check(live.get("session") == "post", "盘后时段 session 就是 post")
        else:
            print(f"   （不在延长时段，跳过时段断言）")
except Exception as exc:                     # noqa: BLE001
    print(f"   （跳过：{type(exc).__name__}: {exc}）")

print("\n" + "=" * 62)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 62)
raise SystemExit(1 if FAIL else 0)
