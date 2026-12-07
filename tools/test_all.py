# -*- coding: utf-8 -*-
"""
全量回归入口 —— 把分层的测试串起来跑一遍，末尾给一张总账。

分三层，粒度和代价都不同，别混着看：

  · **离线单元套件**（不联网，秒级，改了代码就该跑）
        test_filing_diff / test_diff_zh / test_kline / test_market_clock
        test_intraday / test_news / test_stream / test_financials / test_startup
  · **真源套件**（联网打真接口，验证「源站今天还认不认我们这个用法」）
        test_extended_quote / test_stock_tools / test_kb_search / test_agent
  · **端到端 UI 套件**（真浏览器 + CDP，验证页面真的在动）
        uicheck/realtime.mjs    实时推送与去重
        uicheck/ask.mjs         客服问答面板
        uicheck/scenario.mjs    切换标的、差异清单
        uicheck/freshness.mjs   新鲜度与报价渲染

为什么要分开：真源套件会因为源站改字段、代理没开而红，那是**信息**不是回归失败；
离线套件红了才是真回归。所以本脚本把两类分开统计，最后单独给出结论。

UI 套件里有 setInterval / sleep，一个比一个慢；`--all` 会明显变久。
另外它们**共用同一个浏览器实例的启动方式**，串行跑，别改成并行 ——
CDP 抢同一个端口会互相踢掉（踩过）。

跑法：
    # 离线 + 真源（Python 全部）
    ./.venv/Scripts/python.exe tools/test_all.py

    # 只跑离线（改代码时用这个，几秒钟）
    ./.venv/Scripts/python.exe tools/test_all.py --offline

    # 加上端到端 UI（需要先起服务，见 uicheck/README 或 realtime.mjs 头部注释）
    ./.venv/Scripts/python.exe tools/test_all.py --all
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
PY = ROOT / ".venv" / "Scripts" / "python.exe"
if not PY.exists():
    PY = Path(sys.executable)

# (脚本, 展示名, 是否打真源)
OFFLINE = [
    ("test_filing_diff.py", "差异内核（归一化 / 切句 / 对齐）", False),
    ("test_diff_zh.py", "差异中文解释（高亮 / 定性 / 数字）", False),
    ("test_kline.py", "K 线周期（解析 / 重采样 / 裁剪）", False),
    ("test_market_clock.py", "交易时段与缓存 TTL", False),
    ("test_intraday.py", "分时（VWAP / 退化响应）", False),
    ("test_news.py", "新闻（过滤 / 留档 / 合并）", False),
    ("test_stream.py", "实时推送（批量 / 闸门 / 口径）", False),
    ("test_financials.py", "财务基本面与第三方看法", False),
    ("test_startup.py", "启动守卫（端口探测 / netstat 解码）", False),
    ("test_backtest.py", "历史回报回测（归一化 / 年化 / 空洞）", False),
    ("test_advice_summary.py", "收尾摘要（标签 / 措辞边界）", False),
    ("test_fetch_dedupe.py", "行情并发合并（同票只取一次）", False),
    ("test_earnings_calendar.py", "财报日历（裁过去 / 逐日均衡）", False),
    ("test_symbol_index.py", "代码索引（前缀 / 大小写 / 排序）", False),
    ("test_symbol_search.py", "选股搜索（清单 / 噪声过滤 / 超时）", False),
    ("test_concepts.py", "炒股百科（中美口径 / 例子 / 动画规格）", False),
]
LIVE = [
    ("test_quote_fallback.py", "行情降级链", True),
    ("test_extended_quote.py", "延长时段报价", True),
    ("test_stock_tools.py", "工具层（打真源）", True),
    ("test_kb_search.py", "知识库检索", True),
    ("test_agent.py", "客服 agent", True),
]

# 需要**真实模型 Key** 的套件。没配 Key 时自己跳过（返回 0 通过 0 失败），
# 不算失败 —— 「未启用」和「跑挂了」是两件事。
MODEL = [
    ("test_model_live.py", "MVP-9 真实模型四项", True),
]

# (脚本, 展示名)。UI 套件必须**串行**跑，且服务要已在 5173 上。
UI = [
    ("realtime.mjs", "实时推送与去重"),
    ("ask.mjs", "客服问答面板"),
    ("scenario.mjs", "切换标的与差异清单"),
    ("freshness.mjs", "新鲜度与报价渲染"),
    ("backtest.mjs", "历史回报回测面板"),
]

# 「半 UI」套件：**不需要浏览器**，只打接口 + 校验渲染纯函数。
# 单独一层是因为它能在任何环境跑（含无 GUI 的沙箱），
# 而上面的 `UI` 需要真 Edge —— 起不来时不该让整块变成红灯。
# 跑它同样需要一个已经在监听的服务，地址取 FL_BASE（默认 5173）。
API_UI = [
    ("backtest_render.mjs", "回测渲染与失败路径"),
    ("backtest_anim.mjs", "选股搜索与逐日动画"),
    ("picker_list.mjs", "下拉清单与模糊搜索"),
    ("concepts.mjs", "炒股百科（接口 + 动画渲染器）"),
    # 不需要服务：直接从 index.html 抽取格式化 / 日期函数来跑
    ("price_format.mjs", "价格显示精度"),
    ("month_picker.mjs", "月份选择器逻辑"),
]

_CONCL = re.compile(r"结论：(\d+) 通过 / (\d+) 失败")


def run_one(script: str) -> tuple[int, int, float, str]:
    """跑一个套件，返回 (通过, 失败, 耗时秒, 原始输出)。"""
    t0 = time.time()
    try:
        p = subprocess.run(
            [str(PY), str(TOOLS / script)],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=900,
        )
        out = (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 0, 1, time.time() - t0, "⏱ 超时（900 秒）"

    cost = time.time() - t0
    m = None
    for m in _CONCL.finditer(out):
        pass                       # 取最后一次出现的结论行
    if not m:
        return 0, 1, cost, out[-800:] or "（没有输出）"
    return int(m.group(1)), int(m.group(2)), cost, out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="只跑离线套件")
    ap.add_argument("--all", action="store_true", help="连端到端 UI 一起跑")
    ap.add_argument("--api", action="store_true",
                    help="跑不需要浏览器的接口层（需服务已在 FL_BASE 上监听）")
    ap.add_argument("--quiet", action="store_true", help="只打印失败的套件输出")
    args = ap.parse_args()

    groups = [("离线单元套件", OFFLINE)]
    if not args.offline:
        groups.append(("真源套件", LIVE))
        groups.append(("真实模型套件（没配 Key 会跳过）", MODEL))

    grand_pass = grand_fail = 0
    lines: list[str] = []
    offline_pass = offline_fail = 0
    ui_pass = ui_fail = 0          # 只在 --all 时累加，先定义好给末尾的汇总用
    api_pass = api_fail = 0        # 只在 --api / --all 时累加

    for title, suites in groups:
        print("\n" + "═" * 64)
        print(f"  {title}")
        print("═" * 64)
        for script, label, is_live in suites:
            p, f, cost, out = run_one(script)
            grand_pass += p
            grand_fail += f
            if not is_live:
                offline_pass += p
                offline_fail += f
            mark = "✅" if f == 0 else "❌"
            print(f"{mark} {label:<28} {p:>4} 通过 / {f} 失败   {cost:>6.1f}s")
            lines.append(f"{label}: {p}/{f}")
            if f and not args.quiet:
                print("   " + "\n   ".join(
                    x for x in out.splitlines() if x.startswith(("❌", "Traceback", "  File"))
                )[:1500])
            elif args.quiet and f == 0:
                pass

    if args.all:
        print("\n" + "═" * 64)
        print("  端到端 UI（真浏览器 + CDP，需要服务已在 5173 上跑）")
        print("═" * 64)
        ui_dir = ROOT / "tools" / "uicheck"
        for script, label in UI:
            t0 = time.time()
            try:
                p = subprocess.run(
                    ["node", str(ui_dir / script)], cwd=str(ui_dir),
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=900,
                )
                out = (p.stdout or "") + (p.stderr or "")
                m = (_CONCL.search(out)
                     or re.search(r"(\d+)\s*通过\s*/\s*(\d+)\s*失败", out))
                if m:
                    gp, gf = int(m.group(1)), int(m.group(2))
                else:
                    gp, gf = (0, 1) if p.returncode else (0, 0)
            except Exception as exc:                      # noqa: BLE001
                gp, gf, out = 0, 1, f"⚠️ 没能跑起来（服务没起？）：{type(exc).__name__}"
            grand_pass += gp
            grand_fail += gf
            ui_pass += gp
            ui_fail += gf
            print(f"{'✅' if gf == 0 else '❌'} {label:<28} {gp:>4} 通过 / {gf} 失败"
                  f"   {time.time() - t0:>6.1f}s")
            if gf and not args.quiet:
                print("   " + "\n   ".join(
                    x for x in out.splitlines() if x.startswith(("❌", "💥", "⚠️"))
                )[:1500])

    if args.all or args.api:
        base = os.environ.get("FL_BASE", "http://127.0.0.1:5173")
        print("\n" + "═" * 64)
        print(f"  接口层（不需要浏览器，需要服务已在 {base} 上跑）")
        print("═" * 64)
        for script, label in API_UI:
            t0 = time.time()
            try:
                p = subprocess.run(
                    ["node", str(ROOT / "tools" / "uicheck" / script), base],
                    cwd=str(ROOT / "tools" / "uicheck"),
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=900,
                )
                out = (p.stdout or "") + (p.stderr or "")
                m = _CONCL.search(out)
                gp, gf = ((int(m.group(1)), int(m.group(2))) if m
                          else ((0, 1) if p.returncode else (0, 0)))
            except Exception as exc:                      # noqa: BLE001
                gp, gf, out = 0, 1, f"⚠️ 没能跑起来：{type(exc).__name__}: {exc}"
            grand_pass += gp
            grand_fail += gf
            api_pass += gp
            api_fail += gf
            print(f"{'✅' if gf == 0 else '❌'} {label:<28} {gp:>4} 通过 / {gf} 失败"
                  f"   {time.time() - t0:>6.1f}s")
            if gf and not args.quiet:
                print("   " + "\n   ".join(
                    x for x in out.splitlines() if x.startswith(("❌", "  FAIL", "⚠️"))
                )[:1500])

    print("\n" + "═" * 64)
    print(f"  离线单元：{offline_pass} 通过 / {offline_fail} 失败"
          f"   ← 红了就是真回归，必须修")
    if not args.offline:
        py_pass, py_fail = grand_pass - ui_pass - api_pass, grand_fail - ui_fail - api_fail
        print(f"  Python 合计：{py_pass} 通过 / {py_fail} 失败"
              f"   ← 红了先看是不是源站/代理变了")
    if args.all or args.api:
        print(f"  接口层：  {api_pass} 通过 / {api_fail} 失败"
              f"   ← 不需要浏览器，最该进 CI 的一层")
    if args.all:
        print(f"  端到端 UI：{ui_pass} 通过 / {ui_fail} 失败"
              f"   ← 红了多半是断言过时（页面改动让它对不上了）")
    print(f"  总计：    {grand_pass} 通过 / {grand_fail} 失败")
    print("═" * 64)

    # 退出码看全部（含 --all 时的 UI）：任何一层红了都不该悄悄放过去
    return 1 if grand_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
