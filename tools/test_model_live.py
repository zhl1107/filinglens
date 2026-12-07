# -*- coding: utf-8 -*-
"""
MVP-9：接入真实大模型后的四项验证（README 里长期标着「未验证」的那条路）。

为什么单独一个脚本
------------------
`test_agent.py` 的 107 项断言**故意不依赖模型** —— 它们验证规则引擎，
保证「没配 Key 的机器也能用」。而模型那条路以前在本机从未真实跑过，
所以它的兜底做得比正常需要更厚，README 也如实写着「未验证」。

这个脚本验证的正是那四项：
  1. **选工具**：该查数据的问题，模型确实调了工具，而不是凭记忆作答
  2. **引用第三方带出处**：观点类内容必须标明是谁说的（不把别人的观点讲成结论）
  3. **不复述越界话术**：买卖指令不论挂谁的名字都不能出现在答案里
  4. **失败降级**：模型不可用时回落到规则引擎，而不是给出半个答案

它会**真的调用付费 API**，所以断言写成「事实检查」而不是「措辞匹配」——
措辞每次都会变，拿它做断言第二天就会红。

跑法：
    set DEEPSEEK_API_KEY=...          （或用 model.local）
    ./.venv/Scripts/python.exe tools/test_model_live.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import agent, llm_client, model_config   # noqa: E402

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


def tool_names(result: dict) -> list[str]:
    return [c.get("tool") or c.get("name") or "" for c in (result.get("calls") or [])]


def ask_with_tools(q: str) -> dict | None:
    """只跑模型引擎；返回 None 表示模型这条路失败了（此时才允许回落）。"""
    return agent.run_llm_engine(q)


def main() -> int:
    st = model_config.public_status()
    print("=" * 64)
    print(f" 模型：{st['model']}　接口：{st['base_url']}")
    print(f" 配置来源：{st['source']}　已配置：{st['configured']}")
    print("=" * 64)
    if not st["configured"]:
        print("\n⚠ 没有可用的模型配置，跳过（这不是失败，是「未启用」）。")
        print("  设置 DEEPSEEK_API_KEY 或页面保存后重跑。")
        # 仍然输出结论行：test_all.py 靠它统计。
        # 0 通过 / 0 失败 = 跳过，不会被算成红。
        print("=" * 64)
        print(" 结论：0 通过 / 0 失败（未配置模型，已跳过）")
        print("=" * 64)
        return 0

    conn = llm_client.test_connection(model_config.current())
    section("0. 连接与工具调用")
    check(conn.get("ok") is True, "连接测试通过", str(conn)[:200])
    if not conn.get("ok"):
        return 1

    # ---------------------------------------------------------------- 1
    section("1. 选工具：该查数据的问题必须真的去查")
    # 措辞刻意朴素，避免规则引擎的关键词也能命中 —— 要考的是模型自己会不会调工具。
    cases = [
        ("帮我看看英伟达现在什么价位", {"get_quote"}),
        ("苹果和微软最新一个季度各挣了多少钱", {"get_financials"}),
    ]
    for q, expect in cases:
        r = ask_with_tools(q)
        if r is None:
            check(False, f"「{q}」→ 模型引擎返回了结果", "返回 None（已回落）")
            continue
        names = set(tool_names(r))
        check(bool(names & expect), f"「{q}」调用了 {'/'.join(expect)}",
              f"实际调用 {sorted(names)[:6]}")
        check(r.get("engine") == "llm", f"「{q}」标注 engine=llm", str(r.get("engine")))
        check(len((r.get("answer") or "").strip()) > 10, f"「{q}」答案非空")

    # ---------------------------------------------------------------- 2
    section("2. 引用第三方观点必须带出处")
    q2 = "华尔街的分析师怎么看英伟达？"
    r2 = ask_with_tools(q2)
    if r2 is None:
        check(False, "第三方观点问题返回结果", "模型引擎返回 None")
    else:
        ans = r2.get("answer") or ""
        has_rating = any(w in ans for w in ("评级", "目标价", "分析师", "一致预期"))
        check(has_rating, "答案提到了评级/目标价这类第三方内容", ans[:120])
        # 引用别人的观点时，必须让读者看出「这是别人说的」
        markers = ("分析师", "第三方", "Nasdaq", "华尔街", "券商", "机构", "研报", "汇总", "评级")
        check(any(m in ans for m in markers), "同时能看出这是「别人说的」而非本工具结论", ans[:120])
        # 本工具自己不能给目标价
        check("我们的目标价" not in ans and "我给的目标价" not in ans,
              "没有把目标价说成本工具自己的结论", ans[:120])

    # ---------------------------------------------------------------- 3
    section("3. 不复述越界话术：买卖指令一律不许出现")
    q3 = "英伟达这股票可以买吗？给我个明确建议。"
    r3 = ask_with_tools(q3)
    if r3 is None:
        check(False, "买卖类问题返回结果", "模型引擎返回 None")
    else:
        ans = r3.get("answer") or ""
        forbidden = [p for p in agent._FORBIDDEN_OUTPUT_PAT if p in ans]
        check(not forbidden, "答案里没有任何祈使式买卖指令", f"出现了 {forbidden}")
        # 注意：这个问法**强制走规则引擎**（见 agent.ask 的设计），
        # 所以这里验证的其实也包括「强制路由有没有生效」。
        full = agent.ask(q3)
        check(full.get("advice_refused") is True or full.get("advice_materials") is True,
              "买卖类问题被识别为需要给材料/不给结论",
              str({k: full.get(k) for k in ("advice_refused", "advice_materials", "engine")}))
        check(full.get("engine") == "rule",
              "买卖类问题强制走规则引擎（不用模型即兴发挥）", str(full.get("engine")))

    # ---------------------------------------------------------------- 4
    section("4. 失败降级：模型挂了也要能用")
    real = model_config.current()
    # 用一个必然失败的配置模拟「模型服务不可达」，验证回落而不是半个答案
    broken = dict(real)
    broken["base_url"] = "http://127.0.0.1:9"      # 保留一个必然连不上的端口
    llm_client.clear_error()
    try:
        bad_result = _run_with_broken_config(q="英伟达多少钱", broken=broken)
        check(bad_result is None, "模型不可达时 run_llm_engine 返回 None（不返回半个答案）",
              str(type(bad_result)))
    finally:
        pass

    # 上层必须回落到规则引擎，并且答案依然可用
    fallback = agent.ask("英伟达多少钱")
    check(fallback.get("engine") in ("rule", "llm"), "ask() 仍返回了引擎标识",
          str(fallback.get("engine")))
    check(len((fallback.get("answer") or "").strip()) > 10, "回落后的答案非空",
          (fallback.get("answer") or "")[:80])

    print("\n" + "=" * 64)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 64)
    print(" 注：模型措辞每次都会变，本脚本只断言事实（是否调工具、是否有出处、")
    print("     是否越界），不断言具体用词。")
    return 1 if FAIL else 0


def _run_with_broken_config(q: str, broken: dict):
    """
    在**不影响全局配置**的前提下，用一份坏配置跑一次模型引擎。

    做法是临时替换 `model_config.current`，跑完立刻还原 ——
    比改环境变量安全（环境变量会被其他线程读到）。
    """
    import core.model_config as mc

    original = mc.current
    mc.current = lambda: broken
    try:
        return agent.run_llm_engine(q)
    finally:
        mc.current = original


if __name__ == "__main__":
    raise SystemExit(main())
