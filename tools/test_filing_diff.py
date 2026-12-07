# -*- coding: utf-8 -*-
"""
差异检测内核（`core/filing_diff.py`）的单元测试 —— **全离线**，不联网。

为什么现在才补这一份
--------------------
`core/filing_diff.py` 是整个项目最有技术含量的部分，但在 MVP-8 之前它**一个
单元测试都没有** —— 只有 `test_all.py` 里几条打真源的间接断言。这是明显的缺口：
真源断言只能说明「这一份年报跑下来没崩」，说明不了「阈值划得对不对」。

钉住的是四层契约 + 一组真实踩过的坑
----------------------------------
  【1】`normalize` / `similarity`：什么差异该被抹平、什么不该
  【2】`split_sentences`：缩写点号不能切、小数不能切、页码必须清掉
  【3】`match_sentences`：倒排索引不能漏召回、贪心不能一配多
  【4】`align`：四种分类的边界、输出排序、结构
  【5】评估集（`tools/eval/`）暴露出来的真实缺陷回归

【5】里的三条样本是从真实年报里**原样抄出来的**，不是你构造的理想文本 ——
其中两条修掉了，一条**故意不修**，理由写在断言旁边（抬阈值会拆散真改写，
这是评估集给出的反证）。

跑法（不需要启动服务、不需要联网）：
    ./.venv/Scripts/python.exe tools/test_filing_diff.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import filing_diff as fd  # noqa: E402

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


# ---------- 【1】归一化与相似度 ----------


def t_normalize() -> None:
    print("\n【1】normalize / similarity 的契约")

    check(fd.normalize("The Company") == "the company", "大小写被抹平")
    check(fd.normalize("a  b\n\tc") == "a b c", "多余空白被压成一个空格")
    check(fd.normalize("\u201cx\u201d") == '"x"', "弯引号统一成直引号")
    check(fd.normalize("a\u2014b") == "a-b", "破折号统一成连字符")
    check(fd.normalize("\u00a0x") == "x", "不换行空格被吃掉")

    # 行内页码：抹平之后不该留下双空格（分词按空格切，双空格不致命，但会污染展示）
    check(fd.normalize("see page 12 here") == "see here",
          "page NN 被抹掉且不留双空格", repr(fd.normalize("see page 12 here")))

    # 标点**不**抹平 —— 这是有意的：相似度要靠它区分「真改」和「只是少个逗号」
    check(fd.normalize("a, b") != fd.normalize("a b"),
          "normalize 不抹标点（逗号差异保留在归一化文本里）")

    a = "the company may be subject to risk"
    check(fd.similarity(a, a) == 1.0, "完全相同 → 1.0")
    check(fd.similarity("alpha beta", "gamma delta") == 0.0, "完全无交集 → 0.0")
    check(fd.similarity("", a) == 0.0, "空串 → 0.0，不抛异常")
    check(fd.similarity(a, "the company may be subject to risks") < 1.0,
          "改一个词 → 严格小于 1.0")
    check(abs(fd.similarity("a b c", "c b a") - 1.0) < 1e-9, "词序无关（Jaccard 是集合）")

    # 真实场景：两期只差一个逗号，相似度落在 0.82 附近 —— 正是「漏报」高发区
    old = fd.normalize("process complexity including number of mask layers and fabrication steps;")
    new = fd.normalize("process complexity, including number of mask layers and fabrication steps;")
    sim = fd.similarity(old, new)
    check(0.78 < sim < 0.86, "只差一个逗号时相似度约 0.82", f"{sim:.4f}")


# ---------- 【2】切句 ----------


def t_split() -> None:
    print("\n【2】split_sentences 的契约")

    two = fd.split_sentences(
        "The Company faces many risks in its international operations. "
        "It also faces risks in its domestic operations."
    )
    check(len(two) == 2, "两个长句切成两条", str(len(two)))

    # 缩写点号：Inc. 后面不能切
    abbr = fd.split_sentences(
        "Apple Inc. sells phones and other consumer electronics products. "
        "It also sells watches and accessories to customers worldwide."
    )
    check(len(abbr) == 2 and abbr[0].endswith("products."),
          "Inc. 的点号不切句", str(abbr))

    # 小数：3.5 后面不能切
    dec = fd.split_sentences(
        "Revenue grew 3.5 percent in the quarter on strong demand. "
        "Margins fell 120 basis points over the same period of time."
    )
    check(len(dec) == 2, "小数 3.5 的点号不切句", str(dec))

    # 项目符号：强制边界
    bullets = fd.split_sentences(
        "\u2022 first item describing a risk that is long enough to stand alone. "
        "\u2022 second item describing another risk that is also long enough."
    )
    check(len(bullets) == 2 and all("\u2022" not in b for b in bullets),
          "项目符号强制切成两条且符号被去掉", str(bullets))

    # 短句并入上一句
    merged = fd.split_sentences(
        "This sentence is definitely longer than the minimum length threshold. Ok."
    )
    check(len(merged) == 1 and merged[0].endswith("Ok."),
          "短于 MIN_SENT_LEN 的碎片并入上一句", str(merged))

    # 句尾行内页码（老逻辑已处理）
    tail_pg = fd.split_sentences(
        "Some long sentence that keeps going for quite a while. 42"
    )
    check(len(tail_pg) == 1 and "42" not in tail_pg[0],
          "句尾孤立页码被去掉", str(tail_pg))

    # 句中行内页码（评估集踩到的坑：PLTR / SKIN 的 "…prospects. 42 We have…"）
    mid_pg = fd.split_sentences(
        "Any negative outcome from such proceedings could hurt our growth prospects. "
        "42 We have previously been involved in a number of legal proceedings."
    )
    check(len(mid_pg) == 2, "句中页码处也应断开", str(len(mid_pg)))
    check(all("42" not in s for s in mid_pg), "句中页码不出现在任何句子里", str(mid_pg))
    check(all(not s[0].isdigit() for s in mid_pg), "断开后没有句子以数字开头", str(mid_pg))

    # 空输入
    check(fd.split_sentences("") == [], "空文本 → 空列表")
    check(fd.split_sentences("   ") == [], "纯空白 → 空列表")


# ---------- 【3】对齐 ----------


def t_match() -> None:
    print("\n【3】match_sentences 的契约")

    same = fd.match_sentences(
        ["the company faces significant competition in all of its markets"],
        ["the company faces significant competition in all of its markets"],
    )
    check(len(same) == 1 and abs(same[0][0] - 1.0) < 1e-9, "相同句配成一对且分数 1.0", str(same))

    # 一条旧句不能同时配上两条新句
    one_to_many = fd.match_sentences(
        ["the company faces significant competition in all of its markets"],
        ["the company faces significant competition in all of its markets",
         "the company faces significant competition in all of its markets"],
    )
    check(len(one_to_many) == 1, "一句旧句不会配给两条新句", str(len(one_to_many)))

    # 完全无关不配对
    none_pair = fd.match_sentences(
        ["alpha beta gamma delta epsilon zeta eta theta"],
        ["iota kappa lambda mu nu xi omicron pi"],
    )
    check(none_pair == [], "相似度低于 RELATED_THRESHOLD 不配对", str(none_pair))

    # 真改写：分数应落在 (RELATED, 1) 之间
    rewrite = fd.match_sentences(
        [fd.normalize("Export controls targeting advanced chips would restrict our ability to sell products.")],
        [fd.normalize("Export controls and other restrictions targeting advanced chips would limit our ability to sell products.")],
    )
    check(len(rewrite) == 1 and fd.RELATED_THRESHOLD <= rewrite[0][0] < 1.0,
          "改写被配上且分数在区间内", str(rewrite))

    # 倒排索引不能漏召回：两句共享的长词可能不在「最长 8 个」里，但候选要能兜住
    long_old = [fd.normalize(f"sentence number {i} about semiconductors and memory products") for i in range(50)]
    long_new = list(long_old)
    long_new[37] = fd.normalize("sentence number 37 about semiconductors and memory products updated")
    got = fd.match_sentences(long_old, long_new)
    check(len(got) == 50, "50 句规模下全部配上（索引没漏召回）", str(len(got)))


# ---------- 【4】分类 ----------


def t_align() -> None:
    print("\n【4】align 的四种分类")

    base = "The company faces significant competition in all of its markets."
    extra = "Its supply chain depends on a small number of third party suppliers."
    gone = "Its products are subject to rapid technological change and obsolescence."

    same = fd.align([base], [base])
    check(same.unchanged_count == 1 and not same.modified and not same.added and not same.removed,
          "完全相同 → 全算未变", str(same.stats))

    added = fd.align([base], [base, extra])
    check(len(added.added) == 1 and added.unchanged_count == 1 and not added.removed,
          "新版多一句 → added 1 / removed 0", str(added.stats))

    removed = fd.align([base, gone], [base])
    check(len(removed.removed) == 1 and removed.unchanged_count == 1 and not removed.added,
          "新版少一句 → removed 1 / added 0", str(removed.stats))

    mod = fd.align(
        [fd.normalize("Export controls targeting advanced chips would restrict our ability to sell products.")],
        [fd.normalize("Export controls and other restrictions targeting advanced chips would limit our ability to sell products.")],
    )
    check(len(mod.modified) == 1 and mod.modified[0].similarity < fd.UNCHANGED_THRESHOLD,
          "改写 → modified 1 且相似度低于未变阈值", str(mod.stats))
    check(mod.modified[0].old_text and mod.modified[0].new_text,
          "modified 同时带改动前后原文（便于人工复核）")

    # modified 按相似度升序（改动最大的在前）
    m = fd.align(
        [fd.normalize("alpha beta gamma delta epsilon zeta eta theta iota kappa"),
         fd.normalize("the company faces significant competition in all of its markets today")],
        [fd.normalize("alpha beta gamma delta epsilon zeta eta theta"),
         fd.normalize("the company faces material competition in all of its markets today")],
    )
    sims = [x.similarity for x in m.modified]
    check(sims == sorted(sims) and len(sims) >= 1, "modified 按相似度升序排列", str(sims))

    # 结构
    d = same.to_dict()
    check(set(d) == {"stats", "added", "removed", "modified"}, "to_dict 的键固定", str(list(d)))
    check(d["stats"]["unit"] == "句", "stats 标明单位是句")
    check(fd.align([], []).stats["changed_total"] == 0, "空输入不炸")

    # 兼容旧调用名
    check(fd.split_paragraphs("a " * 40) == fd.split_sentences("a " * 40),
          "split_paragraphs 仍指向 split_sentences")

    # preview 截断
    p = fd.preview("x" * 500, 100)
    check(len(p) == 101 and p.endswith("…"), "preview 按长度截断并加省略号", str(len(p)))


# ---------- 【5】评估集暴露的真实缺陷 ----------


def t_eval_findings() -> None:
    print("\n【5】评估集（tools/eval/）暴露的缺陷回归")

    # ---- 缺陷 A：两期只差一个逗号，被判成「改动」 ----
    # 真实样本：MU/000023/risk_factors/modified/001（评估集里判错，sim=0.8182）
    a_old = "Process complexity including number of mask layers and fabrication steps;"
    a_new = "Process complexity, including number of mask layers and fabrication steps;"
    r = fd.align([a_old], [a_new])
    check(r.unchanged_count == 1 and not r.modified,
          "只差一个逗号 → 判为未变，而不是改动", str(r.stats))

    # 反过来：真的改了词，不能被这条规则放过去
    r2 = fd.align([a_old], ["Process complexity including number of mask layers and testing steps;"])
    check(len(r2.modified) == 1,
          "真的换了一个词 → 仍判为改动（标点规则不误伤）", str(r2.stats))

    # ---- 缺陷 B：句中行内页码把两句并成一句，稀释相似度 ----
    # 真实样本：PLTR/000011/risk_factors/modified/001（评估集里判错，sim=0.6491）
    b_old = ("Any negative outcome from such inquiries or investigations could adversely affect "
             "our business, reputation, financial condition, results of operations, and growth prospects. "
             "42 We have previously been, and are currently, or in the future may become, involved in a "
             "number of legal, regulatory, and administrative inquiries and proceedings, and unfavorable "
             "outcomes in litigation could negatively impact our business, financial conditions, and "
             "results of operations.")
    b_new = ("We have previously been, and are currently, or in the future may become, involved in a "
             "number of legal, regulatory, and administrative inquiries and proceedings, and unfavorable "
             "outcomes in litigation could negatively impact our business, financial conditions, and "
             "results of operations.")
    rb = fd.align(fd.split_sentences(b_old), fd.split_sentences(b_new))
    check("42" not in " ".join(rb.added + rb.removed + [m.old_text for m in rb.modified]),
          "页码 42 不再出现在任何输出里")
    check(not rb.modified,
          "去掉页码后这两句不再被判成「大改动」", str(rb.stats))

    # ---- 缺陷 C（故意不修）：低分区贪心配对会把两句无关的话凑成一对 ----
    # 真实样本：SKIN/017376/risk_factors/modified/002（sim=0.3462，其实是两句无关的话）
    #
    # 直觉上的修法是「把配对下限从 0.34 抬到 0.40」，但评估集给了反证：
    # 边界层（0.34~0.42）11 条里有 10 条是对的，其中 0.3636 / 0.3684 / 0.3696 / 0.3704
    # 四条都是**真改写**。抬高下限会把它们拆成「一删一加」，噪声更大。
    # 所以这条不改，改为钉住「阈值没有被顺手改掉」。
    check(fd.RELATED_THRESHOLD == 0.34,
          "配对下限保持 0.34（抬到 0.40 会拆散 0.36~0.37 的真改写，评估集有反证）",
          str(fd.RELATED_THRESHOLD))
    check(fd.UNCHANGED_THRESHOLD == 0.82,
          "未变阈值保持 0.82（改数字只会把漏报换成误报）", str(fd.UNCHANGED_THRESHOLD))

    c_old = "Any of the above may materially and adversely affect our business, financial condition and results of operations."
    c_new = "If we fail to manage our inventory effectively, our results of operations, financial condition and liquidity may be materially and adversely affected."
    sim = fd.similarity(fd.normalize(c_old), fd.normalize(c_new))
    check(0.34 <= sim < 0.42,
          "这条错配的相似度确实贴着下限（说明它只能靠改阈值解决，而改阈值有反证）",
          f"{sim:.4f}")


def main() -> int:
    t_normalize()
    t_split()
    t_match()
    t_align()
    t_eval_findings()

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
