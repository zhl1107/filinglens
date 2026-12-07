# -*- coding: utf-8 -*-
"""
差异清单中文解释层（`core/diff_zh.py`）的单元测试 —— **全离线**。

为什么单独测这一层
------------------
这一层是「用户看不看得懂」的唯一指望：SEC 原文是英文，模型 Key 不配就没有中文。
它挂掉的症状不是报错，而是**说错话** —— 把「删掉付股息」说成「删掉修饰语」，
把「2025/2024/2023 → 2026/2025/2024」配成「2023 → 2026」。这种错没人会当 bug 报，
但会直接误导人。所以钉住四类性质：

  【1】返回结构：字段名要和 `llm_client.classify_changes` 对齐（上层不分叉）
  【2】高亮可逆：`hl_old` / `hl_new` 去掉标记必须**逐字等于**原文
  【3】定性规则：数字 / 后果 / 关键名词 / 连接词，四类不能互相串
  【4】中文注解：命中词表才注，没命中不瞎编

跑法（不需要联网、不需要服务）：
    ./.venv/Scripts/python.exe tools/test_diff_zh.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import diff_zh as Z  # noqa: E402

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


def strip_marks(s: str) -> str:
    return s.replace(Z.MARK_OPEN, "").replace(Z.MARK_CLOSE, "")


# 真实样本（都来自评估集 / 真实年报，不是构造的理想句子）
CASE_INSERT = (
    "As a result, we incur inventory and manufacturing costs in advance of anticipated sales "
    "that may never materialize.",
    "As a result, we incur inventory and manufacturing costs in advance of anticipated sales "
    "that may never materialize or that may be substantially lower than expected, "
    "particularly in our data center market.",
)
CASE_DELETE = (
    "We may be unable to fund our operations, make scheduled debt payments, pay our dividend, "
    "and make adequate capital investments.",
    "We may be unable to fund our operations, make scheduled debt payments, "
    "and make adequate capital investments.",
)
CASE_NUM = (
    "For 2025, 2024, and 2023, 40%, 41% and 47%, respectively, of our total revenue came "
    "from sales to our top ten customers.",
    "For 2026, 2025, and 2024, 44%, 40% and 41%, respectively, of our total revenue came "
    "from sales to our top ten customers.",
)


def t_shape() -> None:
    print("\n【1】返回结构（要能直接被前端与缓存吃掉）")
    r = Z.explain(*CASE_INSERT, 0.4)
    need = {"nature", "nature_label", "nature_summary", "changes", "hl_old", "hl_new", "zh_source"}
    check(need <= set(r), "字段齐全", str(sorted(set(r))))
    check(r["nature"] in Z.NATURE_LABEL, "nature 落在五项之内", r["nature"])
    check(r["nature_label"] == Z.NATURE_LABEL[r["nature"]], "label 与 nature 对得上")
    check(r["zh_source"] == "rule", "标明了这条中文是规则生成的，没冒充模型")
    check(isinstance(r["changes"], list) and all(
        {"op", "en", "zh"} <= set(c) for c in r["changes"]), "changes 每条都是 op/en/zh")
    check(all(c["op"] in ("add", "del") for c in r["changes"]), "op 只有 add / del")
    try:
        json.dumps(r, ensure_ascii=False)
        ok_json = True
    except (TypeError, ValueError) as exc:
        ok_json = False
        print(f"       {exc}")
    check(ok_json, "结果可 JSON 序列化（要进 /api/diff 的 payload）")
    check(isinstance(r["nature_summary"], str) and r["nature_summary"], "摘要非空")


def t_reversible() -> None:
    print("\n【2】高亮可逆（高亮版必须还是同一段字）")
    for name, (o, n) in (("插入", CASE_INSERT), ("删除", CASE_DELETE), ("数字", CASE_NUM)):
        r = Z.explain(o, n, 0.5)
        check(strip_marks(r["hl_old"]) == o, f"{name}样本：hl_old 去掉标记后逐字还原")
        check(strip_marks(r["hl_new"]) == n, f"{name}样本：hl_new 去掉标记后逐字还原")
        check(r["hl_old"].count(Z.MARK_OPEN) == r["hl_old"].count(Z.MARK_CLOSE),
              f"{name}样本：hl_old 标记成对")
        check(r["hl_new"].count(Z.MARK_OPEN) == r["hl_new"].count(Z.MARK_CLOSE),
              f"{name}样本：hl_new 标记成对")

    r = Z.explain(*CASE_INSERT, 0.4)
    check(Z.MARK_OPEN not in r["hl_old"],
          "纯插入样本：旧版没有标记（没东西可删）")
    check(Z.MARK_OPEN in r["hl_new"], "纯插入样本：新版标出了新增片段")

    r2 = Z.explain(*CASE_DELETE, 0.9)
    check(Z.MARK_OPEN in r2["hl_old"], "纯删除样本：旧版标出了被删片段")
    check(Z.MARK_OPEN not in r2["hl_new"], "纯删除样本：新版没有标记")

    # 标点单独成元，才能把「materialize. → materialize or…」判成插入而不是整词替换
    r3 = Z.explain(*CASE_INSERT, 0.4)
    check(not any(c["op"] == "del" and c["en"].startswith("materialize")
                  for c in r3["changes"]),
          "句末多一句不该被判成「替换掉 materialize.」", str(r3["changes"]))


def t_nature() -> None:
    print("\n【3】定性规则")

    r = Z.explain(*CASE_INSERT, 0.4)
    check(r["nature"] in ("SCOPE_CHANGE", "INTENSIFIED"),
          "纯插入 → 范围变化或加重", r["nature"])
    check("新增" in r["nature_summary"], "摘要说的是「新增…」", r["nature_summary"])

    r = Z.explain(
        "If we are unable to repay our debt, we could face substantial liquidity problems.",
        "If we are unable to repay our debt, we could face substantial liquidity problems "
        "or we could be forced into bankruptcy or liquidation.",
        0.8,
    )
    check(r["nature"] == "INTENSIFIED",
          "新增「破产/清算」→ 风险加重", f"{r['nature']} / {r['nature_summary']}")

    r = Z.explain(
        "Failure to comply may subject us to civil liability, fines and penalties, "
        "or reputational damage.",
        "Failure to comply may subject us to civil liability or reputational damage.",
        0.85,
    )
    check(r["nature"] == "MITIGATED",
          "删掉「罚款与处罚」→ 风险减轻", f"{r['nature']} / {r['nature_summary']}")

    r = Z.explain(*CASE_DELETE, 0.93)
    check(r["nature"] == "SCOPE_CHANGE" and "股息" in r["nature_summary"],
          "删掉「付股息」是**内容**变化，不是「删掉修饰语」",
          f"{r['nature']} / {r['nature_summary']}")

    r = Z.explain(
        "Our platforms include content such as misinformation and fraud.",
        "Our platforms include content, for example misinformation and fraud.",
        0.9,
    )
    check(r["nature"] == "WORDING",
          "只换连接词 → 仅措辞", f"{r['nature']} / {r['nature_summary']}")

    r = Z.explain("We expect to continue to increase our sales outside the United States.",
                  "We aim to increase our sales outside the United States.", 0.9)
    check(r["nature"] in ("WORDING", "SCOPE_CHANGE"),
          "expect to continue → aim 能定性且不崩", r["nature"])

    # 完全相同 / 只差标点：不能声称「实质变了」
    r = Z.explain("The same sentence.", "The same sentence.", 1.0)
    check(r["nature"] == "WORDING" and "完全相同" in r["nature_summary"],
          "完全相同 → 说「完全相同」，不编造变化", r["nature_summary"])

    r = Z.explain("Process complexity including mask layers.",
                  "Process complexity, including mask layers.", 0.9)
    check(r["nature"] == "WORDING", "只差标点 → 仅措辞", r["nature"])


def t_numbers() -> None:
    print("\n【4】数字变化（这是清单里信息密度最高的东西）")

    r = Z.explain(*CASE_NUM, 0.66)
    check("数字" in r["nature_summary"], "摘要里点明是数字变化", r["nature_summary"])
    # 关键：不能按位置硬配对 —— 会得出「2023 → 2026」这种假结论
    check("2023 → 2026" not in r["nature_summary"],
          "多数字时**不按位置硬配对**", r["nature_summary"])
    check("2025" in r["nature_summary"] and "2026" in r["nature_summary"],
          "旧集与新集都如实列出")

    r = Z.explain("A fine of $1.2 million was imposed.", "A fine of $4.8 million was imposed.", 0.8)
    check("1.2 → 4.8" in r["nature_summary"],
          "只有一个数字变时给精确的「旧 → 新」", r["nature_summary"])

    r = Z.explain("The agreement runs through 2025.",
                  "The agreement runs through 2027 and renews automatically.", 0.7)
    check("2025 → 2027" in r["nature_summary"], "年份变化被精确指出", r["nature_summary"])


def t_gloss() -> None:
    print("\n【5】中文注解（命中才注，不瞎编）")

    r = Z.explain(*CASE_INSERT, 0.4)
    check("数据中心" in r["nature_summary"], "data center → 数据中心", r["nature_summary"])
    check(any(c["zh"] == "数据中心" for c in r["changes"]),
          "changes 里也带中文注解", str(r["changes"]))

    r = Z.explain(*CASE_DELETE, 0.93)
    check(r["nature_summary"].count("股息") == 1,
          "同一个注解不重复出现", r["nature_summary"])

    # 词表里没有的表达：不许瞎注
    r = Z.explain("The zorblax quuxed the frobnicator.",
                  "The zorblax quuxed the frobnicator twice.", 0.8)
    check(all(not c["zh"] for c in r["changes"]),
          "没命中词表时 zh 为空，不编中文", str(r["changes"]))


def t_time_phrases() -> None:
    """时间表达：把「财年季度」换成「具体月份」不是条件变化。

    这是真实踩到的：NVDA 2026 10-K 把
        During the third quarter of fiscal year 2023
    改成
        In August 2022
    词面上一个 2023、一个 2022，旧代码判成「条件变化」，摘要写
    「表述被替换：… → …」。用户看到的是「为什么从 2023 年变到 2022 年了」——
    定性错了，这条记录就白读了。
    """
    print("\n【6】时间表达：财年季度 ↔ 具体月份")

    OLD = ("During the third quarter of fiscal year 2023, the USG announced export "
           "restrictions and export licensing requirements targeting China’s "
           "semiconductor and supercomputing industries.")
    NEW = ("In August 2022, the USG announced export restrictions and export licensing "
           "requirements targeting China’s semiconductor and supercomputing industries.")
    r = Z.explain(OLD, NEW)
    check(r["nature"] == "WORDING", "财年季度 → 具体月份判成「仅措辞」", r["nature"])
    check("事实没变" in r["nature_summary"], "摘要明说事实没变", r["nature_summary"])
    check("2023 财年第三季度" in r["nature_summary"] and "2022 年 8 月" in r["nature_summary"],
          "两侧时间都翻成了中文（不是把 2022/2023 直接甩给读者）",
          r["nature_summary"])
    zh = {c["op"]: c["zh"] for c in r["changes"]}
    check(zh.get("del") == "2023 财年第三季度", "删除片段带中文注解", str(zh))
    check(zh.get("add") == "2022 年 8 月", "新增片段带中文注解", str(zh))
    check(r.get("time_change") is True, "explain 标出了 time_change，供上层摘要使用")

    # 页面顶部那句浅色说明（summary_zh）不能再说「数字表述发生变化：2023 → 2022」
    # —— 那句话正是用户困惑的直接来源。
    from core import diff_reader  # 局部导入：只有这两条断言需要

    line = diff_reader.summary({"old_text": OLD, "new_text": NEW, **r})
    check("2023 → 2022" not in line, "summary_zh 不再输出「2023 → 2022」", line)
    check("时间表述" in line, "summary_zh 改为说明时间说法变了", line)

    # 第二例：Q2 FY2024 → July 2023（真实存在）
    r2 = Z.explain(
        "During the second quarter of fiscal year 2024, the USG also informed us of an additional licensing requirement for a subset of A100 and H100 products.",
        "In July 2023, the USG also informed us of an additional licensing requirement for a subset of A100 and H100 products.")
    check(r2["nature"] == "WORDING", "第二例同样判成「仅措辞」", r2["nature"])

    # 反向：变笼统也要说清方向
    r3 = Z.explain(
        "In August 2022, the USG announced export restrictions.",
        "During the third quarter of fiscal year 2023, the USG announced export restrictions.")
    check(r3["nature"] == "WORDING" and "笼统" in r3["nature_summary"],
          "月份 → 财年季度 时说明「变笼统」", r3["nature_summary"])

    # 年份差很多：不能再说「同一件事」
    r4 = Z.explain(
        "In August 2022, the USG announced export restrictions.",
        "In August 2025, the USG announced export restrictions.")
    check(r4["nature"] == "SCOPE_CHANGE", "前后差 3 年不判「仅措辞」", r4["nature"])
    check("请核对" in r4["nature_summary"], "差多年时提示核对是否换了事件", r4["nature_summary"])

    # 时间 + 实质内容一起变：不能被时间规则吞掉
    r5 = Z.explain(
        "In October 2023, the USG announced new and updated licensing requirements that became effective in our fourth quarter of fiscal year 2024.",
        "In October 2023, the USG announced new and updated licensing requirements for exports to China and Country Groups D1, D4, and D5.")
    check(r5["nature"] == "SCOPE_CHANGE", "时间没变、条款变了仍然是条件变化", r5["nature"])

    # 纯时间判定本身
    check(Z._is_time_only("During the third quarter of fiscal year 2023"), "财年季度是纯时间")
    check(Z._is_time_only("In August 2022"), "月份+年份是纯时间")
    check(Z._is_time_only("In May 2022"), "May 当月份也算纯时间")
    check(not Z._is_time_only("may be delayed until 2027"), "含情态动词的句子不是纯时间")
    check(not Z._is_time_only("the third quarter"), "没有年份不算（否则就是在猜）")
    check(not Z._is_time_only("August 2022 revenue"), "带业务词就不是纯时间")


def t_robust() -> None:
    print("\n【7】健壮性")

    for args in (("", ""), ("", "Some new sentence."), ("Some old sentence.", "")):
        try:
            r = Z.explain(*args, 0.0)
            ok = isinstance(r.get("nature_summary"), str)
        except Exception as exc:                              # noqa: BLE001
            ok = False
            print(f"       抛异常：{type(exc).__name__} {exc}")
        check(ok, f"空输入不炸（{args[0][:8]!r} / {args[1][:8]!r}）")

    long_old = " ".join(["word"] * 400)
    long_new = long_old + " appended clause that goes on and on."
    try:
        r = Z.explain(long_old, long_new, 0.9)
        ok = strip_marks(r["hl_new"]) == long_new
    except Exception as exc:                                  # noqa: BLE001
        ok = False
        print(f"       抛异常：{type(exc).__name__} {exc}")
    check(ok, "超长文本可还原，不炸")

    # 高亮标记用的控制字符不能出现在正常文本里（否则前端切段会错位）
    r = Z.explain(*CASE_INSERT, 0.4)
    check("\u0001" not in strip_marks(r["hl_old"]) and "\u0002" not in strip_marks(r["hl_new"]),
          "去掉标记后不残留控制字符")


def main() -> int:
    t_shape()
    t_reversible()
    t_nature()
    t_numbers()
    t_gloss()
    t_time_phrases()
    t_robust()

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
