"""
三、披露差异检测内核（项目最核心的部分）

输入同一家公司两期的同一章节（默认 10-K 的 Item 1A 风险因素），
输出「跟上一期比，它自己承认变了什么」：

    added     本期新增的内容块
    removed   本期删掉的内容块
    modified  两期都有、但内容改了（句子级精度，附改动前后原文）
    unchanged 实质未变的句子数

为什么对齐单位是「句子」而不是「段落」
--------------------------------------
第一版用段落对齐，实测假阳性很高。原因是段落边界不稳定：
同一段内容在两期可能被切成不同长度，于是产生大量假的
「新增 / 删除 / 改动」。例如 NVDA 的一段结尾句在两期分别被切在
不同位置，就被判成一条「删除」加一条「改动」。

句子的边界由语法（句末标点、项目符号）决定，不随排版漂移，
因此跨年对齐稳定得多。代价是量级从几百段涨到上千句，
所以匹配用倒排索引加速，避免 O(N×M) 全量比较。

设计要点
--------
1. 归一化只消除「不该算变化」的差异：大小写、空白、引号形态。
2. 相似度用词集合的 Jaccard。句子短，Jaccard 比在长段落上准。
3. 对齐用全局贪心（按相似度降序配对），避免「先到先得」造成错配。
4. 只输出结构，不做解释；解释交给上层大模型，且必须带原文引用。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, asdict

# ---------- 阈值（可调）----------

# 低于这个相似度认为两句无关
RELATED_THRESHOLD = 0.34
# 高于这个相似度认为实质未变
UNCHANGED_THRESHOLD = 0.82
# 短于这个长度的句子并入上一句（太短的句子对齐不可靠）
MIN_SENT_LEN = 30
# 聚合相邻句子成块时允许的间隔（跳过的句子数）
BLOCK_GAP = 1

# ---------- 文本归一化 ----------

_QUOTE_MAP = {
    "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-",
    "\u00a0": " ",
}

# 切句时要保护的点号（缩写、编号、小数）
_ABBREV = [
    "Inc", "Corp", "Ltd", "Co", "Llc", "Lp", "Plc", "No", "Vs", "Etc",
    "Mr", "Ms", "Mrs", "Dr", "St", "Jr", "Sr", "E.g", "I.e", "Cf",
    "U.S", "U.K", "D.C", "F.Y", "Q1", "Q2", "Q3", "Q4",
]


def normalize(text: str) -> str:
    """归一化掉不该算变化的差异。

    只抹「不该算变化」的东西：大小写、空白、引号与破折号形态、行内页码。
    **标点本身是有意保留的** —— 相似度要靠它区分「真改」和「只是少个逗号」。
    代价是「只差标点」的两句相似度到不了 1.0（约 0.82），会被判成改动；
    这个反例由 `align()` 里的 `_alnum_only` 精确判断兜住，而不是把标点一起抹掉
    （抹掉标点会让所有相似度整体上浮，反而制造漏报）。
    """
    for src, dst in _QUOTE_MAP.items():
        text = text.replace(src, dst)
    text = text.lower()
    # 先删页码再压空白，否则删完会留下双空格
    text = re.sub(r"\bpage\s+\d+\b", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _alnum_only(normalized_text: str) -> str:
    """只留字母数字：用来判断「两处文本的差异是否仅在标点」。

    为什么需要它：`similarity()` 是词集合 Jaccard，逗号粘在词尾会变成不同的
    token（`complexity,` vs `complexity`），于是「只多了一个逗号」拿到 0.82 ——
    正好卡在未变阈值下面，被报成「内容改动了」。而它其实是纯噪声。
    （真实样本：MU 的 10-K 里 `process complexity including` 改成
    `process complexity, including`，评估集里判为误报。）
    """
    return _ALNUM_RE.sub(" ", normalized_text).strip()


def _tokens(normalized_text: str) -> set[str]:
    return set(normalized_text.split())


def similarity(a_norm: str, b_norm: str) -> float:
    """句子相似度，0~1，词集合的 Jaccard。"""
    ta, tb = _tokens(a_norm), _tokens(b_norm)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


# ---------- 切句 ----------


def _protect_abbrev(text: str) -> str:
    for abbr in _ABBREV:
        text = re.sub(rf"\b{re.escape(abbr)}\.", abbr + "<DOT>", text, flags=re.IGNORECASE)
    # 数字小数点，如 3.5 、 12.34
    text = re.sub(r"(\d)\.(\d)", r"\1<DOT>\2", text)
    return text


def split_sentences(text: str) -> list[str]:
    """
    把章节文本切成句子。项目符号（•）强制作为边界，
    因为风险因素里的列举项本身就是独立的信息单元。
    """
    if not text:
        return []

    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace("\u2022", " \u2022 ")  # 项目符号前后留空格
    text = _protect_abbrev(text)

    # 行内页码：句末标点后紧跟 1~3 位数字、再接一个大写字母开头的正文。
    # SEC 的 HTML 转纯文本后页码经常落在句子中间，例如
    #   "…growth prospects. 42 We have previously been…"
    # 它既不是句子边界（数字不以大写开头，切句规则不在那里断），又不是正文，
    # 结果把两句糊成一句、把相似度从 ~0.9 稀释到 0.65 —— 于是被判成「大改动」。
    # 处理方式是**直接删掉页码**，让正常的切句规则接手；不能就地断成两句，
    # 否则数字会变成新句的开头。
    # 注意：本步骤必须在 _protect_abbrev 之后 —— 那样 "U.S." 已变成 "U.S<DOT>"，
    # 不会被 (?<=[.!?]) 命中，避免误删缩写后面的数字。
    text = re.sub(r'(?<=[.!?])\s+\d{1,3}\s+(?=[A-Z"(\u2022])', " ", text)

    # 句末标点（后面跟空格 + 大写/引号/项目符号）处切；项目符号前也切
    parts = re.split(r'(?<=[.!?])\s+(?=[A-Z"(\u2022])|(?=\u2022)', text)
    cleaned: list[str] = []
    for p in parts:
        p = p.replace("<DOT>", ".").replace("\u2022", "").strip()
        # 去掉句尾孤立的 1~3 位数字 —— 那是 SEC 文本里混进来的行内页码
        p = re.sub(r"\s+\d{1,3}$", "", p).strip()
        cleaned.append(p)
    parts = cleaned

    # 太短的句子并入上一句，避免碎片成为独立对齐单位
    merged: list[str] = []
    for p in parts:
        if not p:
            continue
        if merged and len(p) < MIN_SENT_LEN:
            merged[-1] = f"{merged[-1]} {p}"
        else:
            merged.append(p)

    return [p for p in merged if len(p) >= MIN_SENT_LEN]


# ---------- 对齐 ----------


def _build_index(norm_sents: list[str]) -> dict[str, list[int]]:
    """倒排索引：用每句较长的若干个词当 key，把候选范围压下来。"""
    index: dict[str, list[int]] = defaultdict(list)
    for i, s in enumerate(norm_sents):
        toks = sorted(_tokens(s), key=len, reverse=True)[:8]
        for t in toks:
            if len(t) > 4:
                index[t].append(i)
    return index


def _candidates(old_tokens: set[str], index: dict[str, list[int]], min_share: int = 2) -> set[int]:
    """收集与本句共享至少 min_share 个 key 的新句下标。"""
    hits: dict[int, int] = defaultdict(int)
    for t in old_tokens:
        if len(t) > 4:
            for j in index.get(t, ()):  # noqa: E501
                hits[j] += 1
    return {j for j, c in hits.items() if c >= min_share}


def match_sentences(
    old_norm: list[str], new_norm: list[str]
) -> list[tuple[float, int, int]]:
    """
    句子级对齐，返回 (相似度, 旧下标, 新下标) 的列表。

    先用倒排索引找候选，再算精确相似度；然后按分数从高到低贪心配对。
    """
    index = _build_index(new_norm)
    candidates: list[tuple[float, int, int]] = []

    for i, o in enumerate(old_norm):
        ot = _tokens(o)
        pool = _candidates(ot, index)
        # 候选太少时退回全量，保证召回
        if len(pool) < 3:
            pool = set(range(len(new_norm)))
        for j in pool:
            score = similarity(o, new_norm[j])
            if score >= RELATED_THRESHOLD:
                candidates.append((score, i, j))

    candidates.sort(key=lambda x: x[0], reverse=True)

    used_old: set[int] = set()
    used_new: set[int] = set()
    matched: list[tuple[float, int, int]] = []
    for score, i, j in candidates:
        if i in used_old or j in used_new:
            continue
        used_old.add(i)
        used_new.add(j)
        matched.append((score, i, j))
    return matched


# ---------- 结果结构 ----------


@dataclass
class ModifiedPair:
    old_text: str
    new_text: str
    similarity: float


@dataclass
class DiffResult:
    added: list[str]
    removed: list[str]
    modified: list[ModifiedPair]
    unchanged_count: int
    old_total: int
    new_total: int

    @property
    def stats(self) -> dict:
        return {
            "old_total": self.old_total,
            "new_total": self.new_total,
            "added": len(self.added),
            "removed": len(self.removed),
            "modified": len(self.modified),
            "unchanged": self.unchanged_count,
            "changed_total": len(self.added) + len(self.removed) + len(self.modified),
            "unit": "句",
        }

    def to_dict(self) -> dict:
        return {
            "stats": self.stats,
            "added": self.added,
            "removed": self.removed,
            "modified": [asdict(m) for m in self.modified],
        }


def _group_blocks(indices: list[int], sentences: list[str], gap: int = BLOCK_GAP) -> list[str]:
    """把下标（近似）连续的句子聚成块，让输出读起来是完整的一段。"""
    if not indices:
        return []
    indices = sorted(indices)
    blocks: list[str] = []
    buf: list[str] = [sentences[indices[0]]]
    prev = indices[0]

    for idx in indices[1:]:
        if idx - prev <= gap + 1:
            buf.append(sentences[idx])
        else:
            blocks.append(" ".join(buf))
            buf = [sentences[idx]]
        prev = idx
    blocks.append(" ".join(buf))
    return blocks


def align(old_sents: list[str], new_sents: list[str]) -> DiffResult:
    """对齐两期句子并分类。"""
    old_norm = [normalize(s) for s in old_sents]
    new_norm = [normalize(s) for s in new_sents]

    matched = match_sentences(old_norm, new_norm)

    matched_old = {i for _, i, _ in matched}
    matched_new = {j for _, _, j in matched}

    removed_idx = [i for i in range(len(old_sents)) if i not in matched_old]
    added_idx = [j for j in range(len(new_sents)) if j not in matched_new]

    modified: list[ModifiedPair] = []
    unchanged = 0
    for score, i, j in matched:
        # 除了看相似度，还要精确判断一次「差异是否只在标点」。
        # 只差一个逗号的相似度约 0.82，刚好掉在未变阈值下面，会被误报成改动；
        # 而它拿不出任何内容差异，不该出现在「改动清单」里。
        if score >= UNCHANGED_THRESHOLD or _alnum_only(old_norm[i]) == _alnum_only(new_norm[j]):
            unchanged += 1
        else:
            modified.append(
                ModifiedPair(
                    old_text=old_sents[i],
                    new_text=new_sents[j],
                    similarity=round(score, 4),
                )
            )

    # 改动按幅度从大到小排，最该看的排前面
    modified.sort(key=lambda m: m.similarity)

    return DiffResult(
        added=_group_blocks(added_idx, new_sents),
        removed=_group_blocks(removed_idx, old_sents),
        modified=modified,
        unchanged_count=unchanged,
        old_total=len(old_sents),
        new_total=len(new_sents),
    )


def diff_texts(old_text: str, new_text: str) -> DiffResult:
    """对外主入口：两份章节全文 → 差异结果。"""
    return align(split_sentences(old_text), split_sentences(new_text))


# 兼容旧调用名
def split_paragraphs(text: str) -> list[str]:
    return split_sentences(text)


def preview(text: str, limit: int = 200) -> str:
    """截断用于列表展示。"""
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"
