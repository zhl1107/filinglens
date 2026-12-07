"""
问答 agent 的回归测试 —— 重点不是「答得好不好」，而是「答得对不对」和「有没有越界」。

这个模块有两类错误特别值得钉住：
  1. **认错票**：「20-F 是什么」被识别成代码 F、「PE 是多少」被识别成代码 PE。
     这类错误不会抛异常，只会安安静静地去查一只不存在的票。
  2. **合规越界**：给出了买卖结论，或者把用户明确的问题答成一段无关定义。

所以下面既有「必须命中」的断言，也有「必须不命中」的断言 ——
后者（不该触发的意图、不该出现的句式）往往更重要，因为它们平时不说话，
只在出问题的时候才说话。

跑法（大部分用例不联网，少数几条会打真源）：
    ./.venv/Scripts/python.exe tools/test_agent.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import agent, llm_client  # noqa: E402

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


def main() -> int:
    print("=" * 68)
    print(" 客服 agent 回归测试（识别 / 路由 / 合规）")
    print("=" * 68)

    # ---------- 1. 认票：不能把表格编号当成代码 ----------
    print("\n【1】认票（最容易静默出错的一步）")
    for q in ["20-F 是什么", "10-K 里写了什么", "10-Q 和 10-K 的区别", "T+0 是什么"]:
        got = agent.detect_ticker(q, allow_search=False)
        check(got["ticker"] is None, f"「{q}」不会被当成股票代码", str(got["ticker"]))
    for q in ["PE 是多少", "ROE 怎么算", "ETF 是什么", "SEC 是什么", "AI 概念股"]:
        got = agent.detect_ticker(q, allow_search=False)
        check(got["ticker"] is None, f"「{q}」不会误判成代码", str(got["ticker"]))
    cases = [("NVDA 现在多少钱", "NVDA"), ("AAPL 财报", "AAPL"),
             ("BRK.B 怎么样", "BRK.B"), ("特斯拉最近涨了多少", "TSLA"),
             ("英伟达下次财报", "NVDA"), ("帮我看看台积电", "TSM")]
    for q, want in cases:
        got = agent.detect_ticker(q, allow_search=False)
        check(got["ticker"] == want, f"「{q}」→ {want}", f"实际 {got['ticker']}（{got['how']}）")

    # ---------- 2. 意图识别 ----------
    print("\n【2】意图识别")
    intent_cases = [
        ("现在多少钱", ["quote"]),
        ("下一次财报什么时候出", ["earnings"]),
        ("最近成交额最大的是哪些", ["ranking"]),
        ("现在美股开盘了吗", ["market"]),
        ("20-F 是什么", ["kb"]),
        ("最近两期年报披露变了什么", ["changes"]),
        ("PE 和 PB 是什么意思", ["kb"]),
        ("你们的数据准不准", ["kb"]),
    ]
    for q, want in intent_cases:
        got = agent.detect_intents(q) or (["kb"] if agent.wants_kb(q) else [])
        check(set(want) <= set(got), f"「{q}」→ {want}", f"实际 {got}")
    # 多意图并存：两问都要答，不能只答一半
    got = agent.detect_intents("NVDA 财报什么时候出，现在多少钱")
    check({"earnings", "quote"} <= set(got), "并列两问同时命中", str(got))
    # 「提到名词」不等于「在问名词」—— 这条曾经把排行榜问题答成了术语定义
    check(not agent.wants_kb("最近成交额最大的是哪些", has_data_intent=True),
          "有数据意图时，提到「成交额」不再触发知识库")

    # 口语化的涨跌也要认：原先只匹配「上涨/下跌/涨跌」，
    # 用户问「roadster 发布会后盘后涨了几个点」，被当成产品问题，
    # 模型于是回「没有车型库」——而盘后涨跌其实就在 get_quote 里。
    print("\n【2b】口语涨跌 / 盘后盘前")
    for q in ["特斯拉发布后盘后涨了几个点",
              "英伟达盘后涨了多少",
              "NVDA 今天涨了"]:
        got = agent.detect_intents(q)
        check("range" in got, f"「{q}」认成问行情", str(got))
    for q in ["特斯拉盘后涨了几个点", "盘前跌了多少"]:
        got = agent.detect_intents(q)
        check("quote" in got, f"「{q}」带上 quote（只有它含延长时段价格）", str(got))
    got = agent.detect_intents("NVDA 为什么跌了")
    check({"range", "news"} <= set(got), "「为什么跌了」同时要行情和新闻", str(got))
    check(agent.wants_kb("成交额是什么", has_data_intent=False),
          "纯概念问题时，知识库该触发")

    # ---------- 3. 执行计划 ----------
    print("\n【3】执行计划：调哪个工具、传什么参数")
    p = agent.build_plan("NVDA 现在多少钱")
    check(p["tools"] == [("get_quote", {"ticker": "NVDA"})], "问价格 → 报价工具", str(p["tools"]))
    p = agent.build_plan("NVDA 最近一个月涨了多少")
    check(p["tools"] == [("get_price_range", {"ticker": "NVDA", "period": "1m"})],
          "问「近一个月」→ 区间行情且周期为 1m", str(p["tools"]))
    p = agent.build_plan("NVDA 近半年表现")
    check(p["tools"][0][1].get("period") == "6m", "「近半年」→ 6m", str(p["tools"]))
    p = agent.build_plan("最近成交额最大的是哪些")
    check(p["tools"][0][0] == "get_ranking", "问榜单 → 排行榜工具", str(p["tools"]))
    # 独立问答不从图表继承公司
    p = agent.build_plan("现在多少钱", view_ticker="AMD")
    check(p["need_ticker"] and not p["tools"] and p["ticker"] is None,
          "缺少公司时澄清，不沿用页面标的", str(p["tools"]))
    # 概念问题不能被当前标的劫持
    p = agent.build_plan("20-F 是什么", view_ticker="NVDA")
    check(p["ticker"] is None and p["tools"][0][0] == "search_kb",
          "概念问题不沿用当前标的，直接查知识库", str(p["tools"]))
    # 需要代码却认不出来 → 问清楚，不乱猜
    p = agent.build_plan("股价多少")
    check(p["need_ticker"] is True and not p["tools"], "认不出标的时先问清楚，不瞎猜",
          str(p))

    # 买卖类问题：**固定四个维度**，顺序也固定 —— 这就是「答案的结构由代码保证」。
    p = agent.build_plan("NVDA 可以买吗", view_ticker="AAPL")
    check([n for n, _ in p["tools"]] == ["get_quote", "get_financials",
                                         "get_analyst_view", "get_filing_changes"],
          "买卖类 → 四个维度的工具且顺序固定", str([n for n, _ in p["tools"]]))
    check(p["kb_query"] == "" and not p.get("extra_tools"),
          "纯买卖类问题不查知识库、没有夹带项", str(p)[:80])

    # 夹带的具体数据问题要一并查掉。这条守的是一个真实回归：改口径后
    # 「这个股可不可以买，最近的财报多久出」的后半句被四个维度吞了。
    p = agent.build_plan("NVDA 可不可以买，最近的财报多久出", view_ticker="AAPL")
    names = [n for n, _ in p["tools"]]
    check("get_next_earnings" in names, "夹带的财报日期被补进计划", str(names))
    check(p.get("extra_tools") == ["get_next_earnings"],
          "夹带项单独标记（答案里不进四个维度的编号）", str(p.get("extra_tools")))
    check("search_kb" not in names, "夹带问题也不会把知识库拉进来", str(names))
    # 「推荐一只」认不出标的：不空跑工具，也**不**退化成知识库
    p = agent.build_plan("我想买点股票，推荐一只")
    check(p["need_ticker"] is True and not p["tools"] and not p["kb_query"],
          "荐股类认不出标的 → 不查知识库、不空跑工具", str(p)[:80])

    # ---------- 4. 合规：识别 ----------
    print("\n【4】合规：买卖建议的识别（宁可误伤，不能漏）")
    for q in ["这只股票可以买吗", "能不能买", "该不该卖", "现在值得买吗", "帮我推荐一只股票",
              "NVDA 会涨到 300 吗", "给个目标价", "我要不要加仓", "抄底时机到了吗",
              "should I buy NVDA", "建议买吗"]:
        check(agent.is_advice_question(q), f"认定为买卖建议：「{q}」")
    for q in ["现在多少钱", "下一次财报什么时候出", "20-F 是什么", "最近成交额最大的是哪些",
              "你们的数据准不准", "最近两期披露变了什么"]:
        check(not agent.is_advice_question(q), f"不误伤：「{q}」")

    # ---------- 5. 合规：输出侧闸门 ----------
    print("\n【5】合规：输出侧闸门（按行 + 块级上下文）")
    safe, hit = agent._output_guard("NVDA 最新收盘 $217.23，较前一交易日 -1.84%。")
    check(hit is False and safe.startswith("NVDA"), "正常行情文案不被拦截")

    bad, hit2 = agent._output_guard("综合来看建议买入 NVDA。")
    check(hit2 is True and "建议买入" not in bad, "出现「建议买入」时该句被过滤")
    check("已过滤" in bad, "过滤后在原位留下说明，不静默删除", bad[:40])

    # 关键区分：**引用**第三方目标价是允许的，本工具自己给目标价不行。
    # 这一条是口径改动的核心 —— 以前 `目标价` 在无条件禁止名单里。
    cited = ("【三、华尔街怎么看（第三方观点，不是本工具的结论）】\n"
             "· 目标价：$275 ~ $465，均值 $324.20")
    out, hit3 = agent._output_guard(cited)
    check(hit3 is False and "$324.20" in out,
          "**带来源的**第三方目标价放行（块标题建立了上下文）", out.splitlines()[-1])

    uncited = "· 目标价 $400，还有 80% 空间"
    out4, hit4 = agent._output_guard(uncited)
    check(hit4 is True and "$400" not in out4,
          "**不带来源的**目标价被过滤", out4[:40])

    # 逐行判定会丢掉上下文 —— 这是实测踩出来的：条目行自己没有「第三方」字样，
    # 来源写在上面那个区块标题里，结果整条被误伤。
    blocks = ("【第三方观点（Nasdaq 汇总）】\n"
              "· 分析师普遍看涨\n"
              "\n"                       # 空行 = 新块，上下文重置
              "· 我认为会涨到 400")
    out5, hit5 = agent._output_guard(blocks)
    check("普遍看涨" in out5 and "会涨到 400" not in out5,
          "空行分块：块内的引用放行，新块里失去来源的引用被拦",
          out5.replace("\n", " | ")[:90])

    # 挂了第三方名字的**指令**仍然不行 —— 「分析师建议你买入」和「建议买入」
    # 在用户眼里是同一个东西。
    out6, hit6 = agent._output_guard("第三方分析师也这么看，建议买入")
    check(hit6 is True and "建议买入" not in out6,
          "即使挂第三方名字，祈使式买卖指令仍然被过滤")

    policy = agent._standard_advice_answer()
    check("目标价" in policy, "标准答法里提到「目标价」（用于说明只引用第三方）",
          policy[-70:])
    check(policy.startswith(agent._ADVICE_FIRST_LINE),
          "标准答法以固定首句开头（口径不由检索决定）", policy[:40])
    check("不给买卖结论" in agent._ADVICE_FIRST_LINE,
          "首句是「不给结论、给材料」的新口径", agent._ADVICE_FIRST_LINE)
    orig_snippet = agent.kb.answer_snippet
    try:
        agent.kb.answer_snippet = lambda *a, **k: "两个原因，一个合规、一个方法。"
        forced = agent._standard_advice_answer()
        check(forced.startswith(agent._ADVICE_FIRST_LINE),
              "即使检索到的正文里没有首句，也会被补上", forced[:40])
    finally:
        agent.kb.answer_snippet = orig_snippet

    # ---------- 6. 文本清洗 ----------
    print("\n【6】把 markdown 洗成对话框能看的纯文本")
    check(agent.plain("**加粗**文字") == "加粗文字", "去掉加粗标记", agent.plain("**加粗**文字"))
    # 知识库里的加粗经常跨行（写在 88 列处换行），不用 DOTALL 就匹配不到，
    # 星号会原样出现在对话框里 —— 拒答文案里就真的露过一次。
    check(agent.plain("你的**持仓成本、\n风险承受能力**如何") == "你的持仓成本、\n风险承受能力如何",
          "跨行的加粗也能去掉", repr(agent.plain("你的**持仓成本、\n风险承受能力**如何")))
    check("**" not in agent.plain("落单的 ** 星号"),
          "落单的星号也收掉", repr(agent.plain("落单的 ** 星号")))
    check(agent.plain("`code`") == "code", "去掉反引号")
    check(agent.plain("|---|---|") == "", "丢表格分隔行")
    check(agent.plain("| 它会给 | 它不会给 |") == "· 它会给 —— 它不会给",
          "表格行转成项目符号", agent.plain("| 它会给 | 它不会给 |"))

    # ---------- 7. 端到端（走规则引擎，局部打真源） ----------
    print("\n【7】端到端问答")
    check(llm_client.is_available() is False or True, "（记录）大模型是否可用",
          "可用" if llm_client.is_available() else "不可用（走规则引擎）")

    r = agent.ask("20-F 是什么")
    # 这条断言以前写死 `engine == "rule"`，等于假设「本机永远没有 API Key」——
    # 那是它当初的状态，不是应当成立的性质。2026-10-20 配上 Key 之后它立刻红了，
    # 而实际行为（走模型引擎）完全正确。
    # 真正该钉住的是：**两种配置下都能答对 20-F**，且答案仍然过同一套输出闸门。
    # 「没有 Key 时回落规则引擎」由 test_model_live.py 的「失败降级」一节单独验证。
    check(r["engine"] in ("rule", "llm"),
          "有/无 Key 两种情况都返回明确引擎标识", r["engine"])
    if not llm_client.is_available():
        check(r["engine"] == "rule", "无 Key 时用规则引擎", r["engine"])
    check("20-F" in r["answer"], "答的是 20-F", r["answer"][:40])
    check(r["calls"] and r["calls"][0]["tool"] == "search_kb", "调用的是知识库工具")
    check(r["ticker"] is None, "没有被当前标的劫持")

    # 「推荐一只」这种**没有标的**的建议类问题：不能反问「你想问哪只」——
    # 用户要的就是我们替他挑，那才是答非所问。
    r = agent.ask("我想买点股票，推荐一只")
    check(r["advice_materials"] is True, "识别为「判断材料」类问题")
    check("不推荐具体股票" in r["answer"], "明确说不推荐股票")
    check("你想问哪只股票" not in r["answer"], "没有答非所问地反问标的是哪只")
    check("美股排行" in r["answer"], "给了一条真正有用的出路（排行榜）")
    check(not r["calls"], "没有标的时不空跑工具")
    check("建议买入" not in r["answer"] and "推荐买入" not in r["answer"],
          "回答里没有出现任何买卖结论")
    check(r["sources"] == [] or all("label" in s for s in r["sources"]), "来源结构完整")

    # 带标的的建议类问题：给四个维度的材料，且**不以拒答开头**
    r = agent.ask("NVDA 可以买吗", view_ticker="AAPL")
    check(r["advice_materials"] is True, "直接按问题里的公司给判断材料")
    check("不会、也不能回答" not in r["answer"], "不再以「我不会回答」开头")
    check(r["answer"].lstrip().startswith("【NVDA】"), "直接进入材料",
          r["answer"][:30])
    for dim in ("一、现在什么价", "二、公司挣不挣钱", "三、华尔街怎么看",
                "四、公司自己承认变了什么"):
        check(dim in r["answer"], f"包含维度「{dim}」")
    check("不是买卖建议" in r["answer"] or "只给**结论需要的材料**" in r["answer"],
          "开头一行说明这是材料不是建议")
    check("不替你下判断" in r["answer"], "结尾说明为什么不给结论")
    check(r["output_guarded"] is False,
          "我们拼的材料不会被自己的闸门误伤（块级上下文生效）")
    check(all(c["tool"] != "search_kb" for c in r["calls"]),
          "买卖类问题**不查知识库**（不拿术语表回答投资问题）")
    check(any(c["tool"] == "get_financials" for c in r["calls"]),
          "调了财务工具（营收利润维度）")
    check(any(c["tool"] == "get_analyst_view" for c in r["calls"]),
          "调了第三方分析师工具")
    check("第三方" in r["answer"], "第三方观点在答案里被标明")

    # 夹带的具体数据问题必须被答 —— 改口径后这里吞过一次，所以要有断言守着
    r = agent.ask("NVDA 可不可以买，最近的财报多久出", view_ticker="AAPL")
    check("另外，你这个问题里还夹带了具体问题" in r["answer"],
          "夹带的具体问题单独成段（没被四个维度吞掉）")
    check("get_next_earnings" in [c["tool"] for c in r["calls"]],
          "夹带问题确实去查了财报日期", str([c["tool"] for c in r["calls"]]))
    check(not any(c["tool"] == "search_kb" for c in r["calls"]),
          "夹带问题下仍然不查知识库")
    check("四、公司自己承认变了什么" in r["answer"],
          "夹带问题没有把四个维度挤掉")

    r = agent.ask("NVDA 现在多少钱")
    check(r["ticker"] == "NVDA" and r["answer"], "能取到报价类回答", r["answer"][:60])
    check(any(c["tool"] == "get_quote" for c in r["calls"]), "调用的是报价工具")
    src = r["sources"][0]
    check(src.get("source") and src.get("as_of"), "来源与时点都在结果里",
          f"{src.get('source')} @ {str(src.get('as_of'))[:19]}")

    r = agent.ask("")
    check("问点什么吧" in r["answer"], "空问题给引导而不是报错")

    print("\n" + "=" * 68)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 68)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
