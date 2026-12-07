# -*- coding: utf-8 -*-
"""
差异清单的**中文解释层**（规则兜底，不需要大模型）。

为什么要有这一层
----------------
差异清单拿到的是 SEC 原文 —— 英文。原来的设计是「配了 `DEEPSEEK_API_KEY`
就让模型给条中文说明，没配就只显示英文原文」。实际用起来，没配 Key 的机器上
整块清单全是英文，用户的第一反应是「看不懂，这一块到底是什么」（原话）。

所以这里补一条**不依赖模型的规则路径**，做三件事：

1. **定位**：词级 diff 找出这一条到底删了什么、加了什么（原文里高亮）。
2. **定性**：按规则判一个变化性质 —— 数字更新 / 加重 / 减轻 / 范围变化 / 仅措辞。
3. **说人话**：用中文把「改的位置 + 改的性质 + 数字怎么变」讲清楚，
   并对高频金融表达配中文注解。

**这一层不假装能翻译。** 逐句翻译需要模型，规则做不到，硬凑只会产出
半中半英的垃圾。所以中文负责「说清发生了什么」，英文只作为证据引用 ——
用户看不懂整句，但能看懂「它把 2024 改成了 2025」「它删掉了『付股息』这一项」。

和 `llm_client.classify_changes` 的关系
--------------------------------------
两者产出的字段**同名同形**（`nature` / `nature_label` / `nature_summary`），
上层逻辑因此不用分叉：

    有 Key  → 模型判定（更准，能理解语义）覆盖规则判定
    没 Key  → 规则判定兜底（本模块）

模型路径挂了也**不能**让清单退回全英文 —— 这是「降级要有兜底」，
不是「降级要静默变差」。
"""

from __future__ import annotations

import difflib
import re

# 高亮标记：用两个控制字符包住「被删 / 被加」的片段。
# 前端按这两个字符切段渲染 <mark>，正文本身用 textContent 写入 —— 不做 HTML 拼接，
# 因为这段文字来自 SEC 外部文件，拼 HTML 等于把 XSS 口子开在自己家。
MARK_OPEN = "\u0001"
MARK_CLOSE = "\u0002"

# 变化性质（与 llm_client 的五项一一对应，前端共用同一套中文标签）
NATURE_LABEL = {
    "NEW_RISK": "新增风险",
    "INTENSIFIED": "风险加重",
    "MITIGATED": "风险减轻",
    "SCOPE_CHANGE": "条件变化",
    "WORDING": "仅措辞",
}

# 触发「这条在讲坏结果」的词。刻意**不放** may / could / might ——
# 风险因素里几乎每句都有情态动词，把它们当信号等于全命中。
_RISK_WORDS = {
    "adverse", "adversely", "material", "materially", "harm", "harms", "harmful",
    "limit", "limits", "restrict", "restricts", "restricted",
    "loss", "losses", "decline", "declines", "declined", "fail", "failure", "failures",
    "penalty", "penalties", "litigation", "liability", "liabilities", "lawsuit",
    "delay", "delays", "delayed", "disrupt", "disruption", "disruptions",
    "shortage", "shortages", "negatively", "risk", "risks", "impair", "impairment",
    "terminate", "termination", "default", "bankruptcy", "liquidation", "fine", "fines",
}

# `limited` / `limiting` 刻意**不在**风险词表里。
# 它们在年报里最常见的用法是「有限（= 小）」—— `caused limited disruption`、
# `including but not limited to` —— 恰好是**降低**或纯套话。放进风险词表后，
# 实测把「and may continue to be absent → caused limited disruption」判成「风险加重」，
# 摘要写成「新增后果表述：caused limited」，纯属误导。
# 表里保留 `limit` / `limits` / `restrict` 这些动词原形，风险信号并不缺。

# 只起限定作用、不改变风险强弱的词。
#
# 除了连接词，还收进了代词/指示词（these / our / its …）和 "addition" 这类
# 纯衔接名词 —— 它们在 diff 片段里出现时几乎总是「句子被重写」的副产物，
# 把 `These` 当成一条变化的实质内容说给人听，等于什么也没说。
_QUALIFIER_WORDS = {
    "including", "includes", "include", "such", "particularly", "especially",
    "for", "example", "in", "particular", "and", "or", "the", "a", "an", "of",
    "as", "like", "also", "additionally", "further", "furthermore", "moreover",
    "however", "but", "plus", "then", "while", "whereas", "e.g", "i.e",
    "these", "this", "that", "those", "there", "their", "its", "our", "we", "us",
    "addition",
}

# 高频金融/法律表达 → 中文注解。
# 只做**短语级注解**，不试图拼成整句译文；长短语优先匹配。
_GLOSSARY: list[tuple[str, str]] = sorted([
    ("realized and unrealized gains or losses", "已实现及未实现的投资收益或损失"),
    ("publicly traded companies", "上市公司"),
    ("investments", "投资"),
    ("investment", "投资"),
    ("material adverse effect", "重大不利影响"),
    ("results of operations", "经营业绩"),
    ("financial condition", "财务状况"),
    ("cash flow", "现金流"),
    ("cash flows", "现金流"),
    ("gross margin", "毛利率"),
    ("gross margins", "毛利率"),
    ("net sales", "净销售额"),
    ("net revenue", "净营收"),
    ("net income", "净利润"),
    ("operating income", "营业利润"),
    ("earnings per share", "每股收益"),
    ("free cash flow", "自由现金流"),
    ("intellectual property", "知识产权"),
    ("artificial intelligence", "人工智能"),
    ("data center", "数据中心"),
    ("supply chain", "供应链"),
    ("third party", "第三方"),
    ("third parties", "第三方"),
    ("class action", "集体诉讼"),
    ("punitive damage", "惩罚性赔偿"),
    ("non-economic damage", "非经济性损害"),
    ("bankruptcy", "破产"),
    ("liquidation", "清算"),
    ("dividend", "股息"),
    ("dividends", "股息"),
    ("inventory", "存货"),
    ("receivables", "应收账款"),
    ("regulatory", "监管"),
    ("regulation", "法规"),
    ("regulations", "法规"),
    ("compliance", "合规"),
    ("cybersecurity", "网络安全"),
    ("cyber", "网络"),
    ("semiconductor", "半导体"),
    ("semiconductors", "半导体"),
    ("export control", "出口管制"),
    ("export controls", "出口管制"),
    ("tariff", "关税"),
    ("tariffs", "关税"),
    ("licensing", "许可"),
    ("shareholder", "股东"),
    ("stockholders", "股东"),
    ("board of directors", "董事会"),
    ("due diligence", "尽职调查"),
    ("revolving credit facility", "循环信贷额度"),
    ("credit facility", "信贷额度"),
    ("interest rate", "利率"),
    ("foreign exchange", "外汇"),
    ("exchange rate", "汇率"),
    ("repurchase", "回购"),
    ("capital expenditure", "资本开支"),
    ("capital expenditures", "资本开支"),
    ("operating expenses", "运营费用"),
    ("revenue", "营收"),
    ("revenues", "营收"),
    ("profitability", "盈利能力"),
    ("liquidity", "流动性"),
    ("goodwill", "商誉"),
    ("impairment", "减值"),
    ("arbitration", "仲裁"),
    ("injunction", "禁令"),
    ("indemnification", "赔偿"),
    ("indemnity", "赔偿"),
    ("force majeure", "不可抗力"),
    ("material weakness", "重大缺陷"),
    ("internal control", "内部控制"),
    ("privacy", "隐私"),
    ("confidential information", "保密信息"),
    ("trade secret", "商业秘密"),
    ("patent", "专利"),
    ("patents", "专利"),
    ("trademark", "商标"),
    ("subsidiary", "子公司"),
    ("subsidiaries", "子公司"),
    ("joint venture", "合资"),
    ("acquisition", "收购"),
    ("divestiture", "剥离"),
    ("restructuring", "重组"),
    ("severance", "遣散"),
    ("headcount", "员工人数"),
    ("commodity", "大宗商品"),
    ("derivative", "衍生品"),
    ("hedging", "套期保值"),
    ("backlog", "在手订单"),
    ("deferred revenue", "递延收入"),
    ("accounts payable", "应付账款"),
    ("working capital", "营运资金"),
    ("credit risk", "信用风险"),
    ("counterparty", "交易对手"),
    ("warranty", "质保"),
    ("recall", "召回"),
    ("product liability", "产品责任"),
    ("clinical trial", "临床试验"),
    ("regulatory approval", "监管批准"),
    ("FDA", "美国食药监局"),
    ("emissions", "排放"),
    ("greenhouse gas", "温室气体"),
    ("net zero", "净零"),
    ("renewable", "可再生"),
    ("energy transition", "能源转型"),
], key=lambda kv: -len(kv[0]))

_TOK = re.compile(r"[A-Za-z][A-Za-z'’\-]*|\d[\d,]*(?:\.\d+)?%?|[^\sA-Za-z0-9]")
# 数字前面**不能紧跟字母/数字/冒号/斜杠**：`A100`、`H200`、`L40S`、`RTX 4090`、`D:1`
# 里的数字是产品型号和分组标签，不是财务数据。实测 NVDA 有一条因此输出
# 「数字更新：旧：2023/2024/1/4/5/100/800/…」—— 那一串全是 GPU 型号，一个都不该算。
# 注意 lookbehind 里必须把「数字」也排掉：只排字母时，`A100` 里的 `00` 仍然会被
# 单独匹配出来（引擎会从被跳过的字符后面重新起匹配），漏得干干净净。
_NUM = re.compile(r"(?<![A-Za-z0-9:\-/])\d[\d,]*(?:\.\d+)?%?")
_WORD = re.compile(r"[A-Za-z][A-Za-z'’\-]*")


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text or "")]


def _nums(text: str) -> list[str]:
    """抽出数字（含百分号）。用来判断「改的是不是具体数字」。"""
    return [n.rstrip(",") for n in _NUM.findall(text or "")]


# ---------- 时间表达 ----------
# 「2023 财年第三季度」和「2022 年 8 月」说的是同一段日子，但词面一个 2023、
# 一个 2022。只按词面看，这类改动会被判成「条件变化」，用户看到的就是
# 「为什么从 2023 年变到 2022 年了」—— 定性一错，整条记录就白读了。
# 所以时间表达要单独认：两边都只是时间，就别报「条件变化」。
_MONTH_EN = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}
_ORD_EN = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_TIME_FILLER = {
    "during", "in", "on", "at", "the", "of", "our", "its", "fiscal", "calendar",
    "year", "quarter", "month", "early", "late", "mid", "and", "through", "to",
}
_TIME_TOKEN = re.compile(r"[a-z]+|\d{4}")
_TIME_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")


def _time_tokens(fragment: str) -> list[str]:
    return _TIME_TOKEN.findall((fragment or "").lower())


def _years(fragment: str) -> set[int]:
    return {int(y) for y in _TIME_YEAR.findall(fragment or "")}


def _is_time_only(fragment: str) -> bool:
    """整段是不是**纯时间表达**：只由年份 / 月份 / 季度 / 介词组成。

    必须带一个四位年份 —— 光有「the third quarter」不足以说明是哪一年，
    拿它去断言「同一事件」就是猜。
    """
    toks = _time_tokens(fragment)
    if not toks or not _years(fragment):
        return False
    for t in toks:
        if t.isdigit():
            continue
        if t in _MONTH_EN or t in _ORD_EN or t in _TIME_FILLER:
            continue
        return False
    return True


def _time_kind(fragment: str) -> str:
    """粗粒度：quarter > month > year。用来判断说法是「变具体」还是「变笼统」。"""
    toks = _time_tokens(fragment)
    if "quarter" in toks:
        return "quarter"
    if any(t in _MONTH_EN for t in toks):
        return "month"
    return "year"


def _time_zh(fragment: str) -> str:
    """把纯时间表达直接写成中文，给前端当逐词注解用。

    'During the third quarter of fiscal year 2023' → '2023 财年第三季度'
    'In August 2022' → '2022 年 8 月'
    """
    toks = _time_tokens(fragment)
    ys = sorted(_years(fragment))
    year = ys[0] if ys else None
    if "quarter" in toks and year:
        q = next((_ORD_EN[t] for t in toks if t in _ORD_EN), None)
        if q:
            cn = "一二三四"[q - 1]
            return (f"{year} 财年第{cn}季度" if "fiscal" in toks
                    else f"{year} 年第{cn}季度")
    month = next((_MONTH_EN[t] for t in toks if t in _MONTH_EN), None)
    if year and month:
        return f"{year} 年 {month} 月"
    return f"{year} 年" if year else ""


def _gloss(fragment: str) -> str:
    """给一段英文配中文注解；一个短语都没命中就返回空串（不瞎编）。"""
    low = (fragment or "").lower()
    if not low:
        return ""
    hits: list[str] = []
    for en, zh in _GLOSSARY:
        if en in low and zh not in hits:
            hits.append(zh)
        if len(hits) >= 4:
            break
    # 去掉互为子串的重复：`regulatory approval → 监管批准` 命中后，
    # 短词 `regulatory → 监管` 再注一遍就成了「监管批准、监管」，读着像结巴。
    kept = [z for z in hits if not any(z != o and z in o for o in hits)]
    if not kept and _is_time_only(fragment):
        # 时间表达词表里查不到，但它本身可以机械地写成中文 —— 别让用户在
        # 「－ 删除 During the third quarter of fiscal year 2023」旁边没有注解
        return _time_zh(fragment)
    return "、".join(dict.fromkeys(kept[:3]))


def _atoms(text: str) -> tuple[list[str], list[int]]:
    """切成词元并记下每个词元的**字符起点**（末尾补一个 len(text) 当哨兵）。

    为什么用字符偏移而不是「拼 token」：拼回去很容易在空白、标点处失真，
    而高亮版和原文必须是同一段字（`hl_old` 去掉标记要能逐字还原）。
    有了偏移，任意区间的原文直接切片，天然精确。

    标点单独成元：否则 `materialize.` 和 `materialize or that…` 会被判成
    「整词替换」而不是「后面插了一段」，那会让中文说明完全说错。
    """
    ms = list(_TOK.finditer(text or ""))
    starts = [m.start() for m in ms] + [len(text or "")]
    return [m.group(0) for m in ms], starts


def _diff_segments(old: str, new: str) -> dict:
    """词元级 diff，返回增删片段与两条带高亮标记的字符串。"""
    a, a_st = _atoms(old)
    b, b_st = _atoms(new)
    sm = difflib.SequenceMatcher(
        None, [x.lower() for x in a], [x.lower() for x in b], autojunk=False
    )

    def cut(text: str, starts: list[int], i: int, j: int) -> str:
        # 区间 [i, j) 的原文：从第 i 个词元起点，切到第 j 个词元的起点
        return text[starts[i]:starts[j]] if i < j else ""

    added: list[str] = []
    removed: list[str] = []
    seg_old: list[str] = []
    seg_new: list[str] = []
    tags: list[str] = []

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        a_chunk = cut(old, a_st, i1, i2)
        b_chunk = cut(new, b_st, j1, j2)
        if tag == "equal":
            seg_old.append(a_chunk)
            seg_new.append(b_chunk)
            continue
        tags.append(tag)
        if tag == "delete":
            removed.append(a_chunk)
            seg_old.append(MARK_OPEN + a_chunk + MARK_CLOSE)
        elif tag == "insert":
            added.append(b_chunk)
            seg_new.append(MARK_OPEN + b_chunk + MARK_CLOSE)
        else:  # replace
            removed.append(a_chunk)
            added.append(b_chunk)
            seg_old.append(MARK_OPEN + a_chunk + MARK_CLOSE)
            seg_new.append(MARK_OPEN + b_chunk + MARK_CLOSE)

    return {
        "added": [x.strip() for x in added if x.strip()],
        "removed": [x.strip() for x in removed if x.strip()],
        "seg_old": seg_old,
        "seg_new": seg_new,
        # 改动结构：`['replace']` 才是「同一位置换个说法」；
        # `['delete', 'insert']` 是「这儿删一句、那儿加一句」。
        # 两者都用 `A → B` 表达，会把不相干的两段说成一对一替换。
        "tags": tags,
    }


def _clip(s: str, limit: int = 78) -> str:
    """截断到 limit 字符，尽量在词边界处断，避免切出半个词。

    首尾会去掉空白与悬空的逗号/分号 —— 这些是 diff 边界的副产物，留在
    说明里只会让人分心（`pay our dividend,` 后面那个逗号就是个例子）。

    78 这个上限是调出来的：再长，摘要本身就成了另一段看不懂的英文；
    再短，`which could be subject to delays and challenges` 这类关键后果就断了。
    """
    s = re.sub(r"\s+", " ", s or "").strip().strip(" ,;:").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    sp = cut.rfind(" ")
    if sp > limit * 0.6:          # 断点太靠前就不折腾了，硬切
        cut = cut[:sp]
    return cut.rstrip(" ,;:") + "…"


def _has_risk(fragments: list[str]) -> bool:
    words = set()
    for f in fragments:
        words.update(_words(f))
    return bool(words & _RISK_WORDS)


def _only_qualifiers(fragments: list[str]) -> bool:
    """增删的片段是否只是限定词（including / such / and …）—— 那算措辞。"""
    words = set()
    for f in fragments:
        words.update(_words(f))
    return bool(words) and words <= _QUALIFIER_WORDS


def _content_words(text: str) -> list[str]:
    """有信息量的词：去掉连接词、限定词、代词之后剩下的部分。"""
    return [w for w in _words(text) if w not in _QUALIFIER_WORDS]


def _pick(fragments: list[str]) -> str:
    """从增删片段里挑一句**最值得引用**的，而不是无脑取第一个。

    为什么需要它：diff 切出来的片段顺序没有任何语义含义。实测 NVDA 的 42 条
    `modified` 里，`added[0]` / `removed[0]` 常常是 `These`、`a`、`an investment`
    这种碎片，直接引用会得到「新增后果表述：These」—— 中文写了等于没写。

    打分维度（都是可解释的，不是玄学权重）：

        内容词数    主权重，一个词 2 分 —— 说得越多越可能承载信息
        命中词表    +6 —— 能立刻配上中文，读者最需要的就是这个
        含风险词    +4 —— 往往正是这一条变化的重点
        总词数 ≤ 1  -5 —— `These` / `a` 这类碎片，哪怕它命中了什么也要压下去

    平局保留原位（`max` 取第一个），保证同样的输入永远给同样的输出。
    """
    if not fragments:
        return ""
    if len(fragments) == 1:
        return fragments[0]

    def score(f: str) -> float:
        ws = _words(f)
        s = len([w for w in ws if w not in _QUALIFIER_WORDS]) * 2 + len(ws) * 0.2
        if _gloss(f):
            s += 6
        if set(ws) & _RISK_WORDS:
            s += 4
        if len(ws) <= 1:
            s -= 5
        return s

    return max(fragments, key=score)


def _num_delta(old: str, new: str) -> dict:
    """把数字变化说清楚：`2024 → 2025`、`2.7 → 2.2`。

    这是整块清单里**信息密度最高**的一件事 —— 财报差异真正要看的往往就是
    「哪个数变了」，而它恰好可以精确地用中文表达，不依赖翻译。

    两个刻意的取舍：

    **不按位置硬配对。** 曾经的写法是「去掉的数字」和「新增的数字」按下标 zip，
    结果把「2025/2024/2023 → 2026/2025/2024」配成「2023 → 2026」——
    看着像结论，实际是假的。数字多于一个时只如实并列旧集与新集。

    **只有一侧有数字时不并列。** 旧集有、新集没有（或反过来）根本不是一个
    「数字更新」，而是「那句话被整段删掉了，顺带带走了里面的数字」。这种时候
    并列会输出「旧：2 → 新：」，`新：` 后面空着，纯属自曝其短。
    """
    o, n = _nums(old), _nums(new)
    if o == n:
        return {"note": "", "gone": [], "came": [], "both": False}
    gone = [x for x in o if x not in n]
    came = [x for x in n if x not in o]
    if not gone and not came:
        return {"note": "", "gone": [], "came": [], "both": False}

    if len(gone) == 1 and len(came) == 1:
        note = f"{gone[0]} → {came[0]}"
    elif gone and came:
        # 并列全集只在两边都短的时候好看。数字一多（十几项财务数据）并列出来
        # 就是一串谁也读不下去的斜杠，这时候只列「变了的」更有用。
        if len(o) + len(n) <= 14:
            note = "旧：" + "/".join(o) + " → 新：" + "/".join(n)
        else:
            note = f"去掉 {'、'.join(gone[:4])}；新增 {'、'.join(came[:4])}"
            if len(gone) > 4 or len(came) > 4:
                note += "（还有更多）"
    elif came:
        note = "新增 " + "、".join(came[:4])
    else:
        note = "去掉 " + "、".join(gone[:4])

    return {"note": note, "gone": gone, "came": came,
            "both": bool(gone) and bool(came)}


def _risk_pick(fragments: list[str], fallback: str) -> str:
    """优先引用**真的含风险词**的那一段。

    「风险加重」的摘要必须指向那个把风险说重的片段。否则会出现
    「新增后果表述：We have experienced periods where」—— 那句里一个后果词都没有，
    读者会以为这句话就是新增的风险。
    """
    hits = [f for f in fragments if set(_words(f)) & _RISK_WORDS]
    return _pick(hits) or fallback


def _two_sided(head: str, removed: list[str], added: list[str],
               best_del: str, best_add: str, substitution: bool) -> str:
    """两边都动过时的说法。

    只有在 diff 明确给出 `replace`（同一个位置换个说法）时才用 `A → B`。
    否则改用「删「A」；增「B」」—— 因为「这儿删一句、那儿加一句」用箭头写，
    读起来就是「A 被换成了 B」，那是假的。
    """
    if substitution and len(removed) == 1 and len(added) == 1:
        return f"{head}：{_clip(best_del)} → {_clip(best_add)}"
    parts = []
    if best_del:
        parts.append("删「" + _clip(best_del, 62) + "」")
    if best_add:
        parts.append("增「" + _clip(best_add, 62) + "」")
    if not parts:
        return f"{head}：见原文"
    return "表述被改写：" + "；".join(parts)


def explain(old_text: str, new_text: str, similarity: float | None = None) -> dict:
    """
    一条 `modified` 的中文解释。返回的字段与 `llm_client.classify_changes` 同名同形。

    返回：
        nature          五项之一
        nature_label    中文标签
        nature_summary  一句中文说明（含被改动片段的引用）
        changes         [{'op': 'add'|'del', 'en': 片段, 'zh': 中文注解}]
        hl_old / hl_new 带高亮标记的原文（前端切段渲染）
        zh_source       'rule'（写明来源，别让人以为这是模型写的）
    """
    seg = _diff_segments(old_text, new_text)
    added, removed = seg["added"], seg["removed"]
    # 改动结构是「同一位置换个说法」，还是「这儿删一句、那儿加一句」？
    # 只有前者才配用 `A → B` 这种写法。
    substitution = seg["tags"] == ["replace"]

    delta = _num_delta(old_text, new_text)
    nums = delta["note"]

    add_risk, del_risk = _has_risk(added), _has_risk(removed)
    best_add, best_del = _pick(added), _pick(removed)

    # 注解按「整段」而不是按片段查 —— 跨片段的短语（`regulatory` + `approvals`）
    # 才能合起来命中，也才能把互为子串的重复注解一次去干净。
    add_gloss = _gloss(" ".join(added))
    del_gloss = _gloss(" ".join(removed))

    # 这一条改动里到底动过几个「词」？只有标点时就是 0 —— 那就是纯标点差异。
    # `altered` 再剥掉连接词/代词，用来判断「除了数字之外还有没有实质内容」。
    changed_words: set[str] = set()
    for frag in added + removed:
        changed_words.update(_words(frag))
    altered = {w for w in changed_words if w not in _QUALIFIER_WORDS}

    # 数字要不要当主角？三种情况：
    #   ① 两侧都有数字，且有 4 个以上数字在变 —— 这是一张数字表被更新了，
    #      措辞怎么变都不如「旧集 → 新集」说得清楚；
    #   ② 干净的一对一，且其余词几乎没动 —— 比如 `2025 → 2027`；
    #   ③ 只有一侧有数字（不是「数字更新」而是「那句话被删了/加了」），
    #      只有当被删/被加的内容本身也很少时才拿它当主角。
    n_gone, n_came = len(delta["gone"]), len(delta["came"])
    precise = n_gone == 1 and n_came == 1
    if delta["both"]:
        use_nums = (n_gone + n_came >= 4) or (precise and len(altered) <= 3)
    else:
        use_nums = len(altered) <= 2
    use_nums = bool(nums) and use_nums

    # ---- 定性 ----
    # 顺序是有讲究的：
    #   ① 三种「没变化」先判掉，绝不给它们安性质；
    #   ② 风险词一增一减是**最该先说**的事 —— 它决定读者要不要往下看；
    #   ③ 数字变化确定、可精确表达，排第三；
    #   ④ 只换连接词最轻，必须排在风险词之后判 —— 否则「including 改成 such as」
    #      会被说成「风险加重」。
    # 只改了时间说法。上层 `diff_reader.summary` 要据此避免把它写成
    # 「数字表述发生变化：2023 → 2022」—— 那句话正是用户困惑的来源。
    time_change = False

    if (old_text or "").strip() == (new_text or "").strip():
        # 防御：正常不该出现（完全相同的句子属于 unchanged），但别在这儿编故事
        nature = "WORDING"
        summary = "两者完全相同"
    elif not changed_words and not nums:
        # 一个单词都没动、数字也没动，只动了标点/空白 —— 不能声称「实质变了」。
        # 注意要把数字算进来：`$1.2 million → $4.8 million` 里一个「词」都没变，
        # 但那是实打实的内容变化。
        nature = "WORDING"
        summary = "仅标点或空白差异"
    elif not added and not removed:
        # 走到这里说明动过词，但 diff 没切出任何片段（极端情况）——
        # 宁可说「拿不准」，也不要凭空安一个性质
        nature = "WORDING"
        summary = "词级差异为空，无法判定性质"
    elif (best_del and best_add and _is_time_only(best_del) and _is_time_only(best_add)
          and len(removed) == 1 and len(added) == 1):
        # 两边都只是时间表达 —— 事实没动，动的是「怎么说这个时间」。
        # 必须排在风险词/数字之前判：「In May 2022」里的 may 是月份不是情态动词，
        # 「2023 → 2022」也不该被算成「数字更新」。
        dy, ay = _years(best_del), _years(best_add)
        gap = min(abs(a - d) for a in ay for d in dy) if dy and ay else 0
        kind_d, kind_a = _time_kind(best_del), _time_kind(best_add)
        old_zh, new_zh = _time_zh(best_del), _time_zh(best_add)
        if gap >= 2:
            nature = "SCOPE_CHANGE"
            summary = (f"时间改了说法：{old_zh} → {new_zh}；"
                       f"前后差 {gap} 年，请核对是不是换了另一件事")
        else:
            nature = "WORDING"
            time_change = True
            if kind_d == "quarter" and kind_a == "month":
                how = "由「财年季度」改成「具体月份」，说法更具体"
            elif kind_d == "month" and kind_a == "quarter":
                how = "由「具体月份」改成「财年季度」，说法更笼统"
            else:
                how = "换了时间的写法"
            summary = f"时间表述{how}：{old_zh} → {new_zh}（同一件事，事实没变）"
    elif add_risk and not del_risk:
        nature = "INTENSIFIED"
        summary = f"新增后果表述：{_clip(_risk_pick(added, best_add))}"
    elif del_risk and not add_risk:
        nature = "MITIGATED"
        summary = f"删掉后果表述：{_clip(_risk_pick(removed, best_del))}"
    elif use_nums:
        nature = "SCOPE_CHANGE"
        summary = f"数字更新：{nums}"
        # 数字之外还动了半句话时补一句，别把「改了数还重写了半句」说成纯数字
        if len(altered - set(_words(nums))) >= 6:
            summary += "；同时调整了表述"
    elif _only_qualifiers(added) and _only_qualifiers(removed):
        nature = "WORDING"
        summary = f"只是连接词/限定词替换：{_clip(best_del)} → {_clip(best_add)}"
    elif add_gloss or del_gloss:
        # 动了具体内容（股息、净销售额、信贷额度这类），但没动风险强弱 ——
        # 「删了个修饰语」和「删掉了付股息这一项」不是一回事，不能混为一谈。
        # 中文注解放在最前面：先给结论，英文只当证据。
        nature = "SCOPE_CHANGE"
        if added and not removed:
            summary = f"新增内容（{add_gloss or '见原文'}）：{_clip(best_add)}"
        elif removed and not added:
            summary = f"删掉内容（{del_gloss or '见原文'}）：{_clip(best_del)}"
        elif add_gloss and del_gloss and add_gloss != del_gloss:
            summary = _two_sided(f"内容被替换（{del_gloss} → {add_gloss}）",
                                 removed, added, best_del, best_add, substitution)
        else:
            summary = _two_sided(f"内容被替换（{add_gloss or del_gloss}）",
                                 removed, added, best_del, best_add, substitution)
    elif added and not removed:
        nature = "SCOPE_CHANGE"
        summary = f"新增限定说明：{_clip(best_add)}"
    elif removed and not added:
        # 「删掉修饰语」和「删掉半句话」要用长度分开 —— 后者是实质内容变化，
        # 说成措辞调整会让人以为可以忽略。
        if len(_content_words(" ".join(removed))) >= 3:
            nature = "SCOPE_CHANGE"
            summary = f"删掉一段内容：{_clip(best_del)}"
        else:
            nature = "WORDING"
            summary = f"删掉修饰语：{_clip(best_del)}"
    else:
        nature = "SCOPE_CHANGE"
        summary = _two_sided("表述被替换", removed, added, best_del, best_add, substitution)

    # 给摘要里的英文片段补中文注解 —— 只注命中词表的短语，没命中就不注。
    # 上面带「（…）」的分支已经写进去了，这里只补没写进去的。
    # 增删两侧的注解合成一串时要逐项去重：`material adverse effect` 与
    # `results of operations` 常同时出现在两侧，直接拼会得到「…；…」两个重复组。
    extra = []
    for chunk in (add_gloss, del_gloss):
        for z in chunk.split("、") if chunk else []:
            if z and z not in summary and z not in extra:
                extra.append(z)
    extra = [z for z in extra if not any(z != o and z in o for o in extra)]
    if extra:
        summary += "（" + "、".join(extra) + "）"
    summary = _clip(summary, 190)

    # 证据清单：只要**带内容词**的片段。`a`、`or`、`These` 这种纯虚词碎片
    # 列出来只会稀释重点 —— 它们对摘要没贡献，对读者也没有。
    changes = []
    for frags, op in ((removed, "del"), (added, "add")):
        kept = [f for f in frags if _content_words(f)]
        for raw in kept[:2]:
            # 注解按**完整片段**查，再截断 —— 否则 `data center` 这种落在
            # 78 字符之后的短语会被截掉，中文注解凭空消失（实测踩过）。
            zh = _gloss(raw)
            f = _clip(raw)
            if f:
                changes.append({"op": op, "en": f, "zh": zh})

    return {
        "nature": nature,
        "nature_label": NATURE_LABEL[nature],
        "nature_summary": summary,
        "changes": changes[:4],
        "time_change": time_change,
        "hl_old": "".join(seg["seg_old"]),
        "hl_new": "".join(seg["seg_new"]),
        "zh_source": "rule",
    }
