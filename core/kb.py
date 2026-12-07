"""
五、本地知识库（术语 / 口径 / 常见问题）

为什么需要它、以及它**不**负责什么
--------------------------------
客服 agent 被问到的绝大多数问题（「现在多少钱」「下次财报什么时候」「披露变了什么」）
是**活数据问题**，必须去调工具查真值，知识库帮不上忙。
知识库真正负责的是三类**稳定知识**：

  1. 术语（10-K / 20-F / 盘前盘后 / 前复权…）—— 模型自己也知道，但容易说得含糊
  2. 本项目的口径与已知限制（数据从哪来、什么粒度、哪里有坑）
  3. 能力边界的标准答法（尤其是「能不能买」这类问题该怎么回）

第 3 类尤其重要：它必须由**项目**给出固定答案，不能交给模型即兴发挥。

实现上刻意零依赖：本机没装 jieba，中文用**二元切分**（bigram）代替分词，
配合 BM25 打分。这个规模的语料（几千字）完全够用，也省掉一个依赖和一个向量库。
"""

from __future__ import annotations

import math
import re
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
KB_DIR = PROJECT_ROOT / "docs" / "kb"

# BM25 参数：k1 控制词频饱和，b 控制长度归一
_K1 = 1.5
_B = 0.75
# 每个命中标题的查询词额外加的分（见 search() 里的说明）
_TITLE_BONUS = 1.4

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_ASCII = re.compile(r"[a-z0-9][a-z0-9._\-]*")

# 这些词几乎出现在每一段里，留在索引里只会稀释信号
_STOP = {
    "the", "a", "an", "of", "and", "or", "to", "is", "are", "in", "on", "for",
    "with", "that", "this", "it", "as", "by", "be", "at", "from", "we", "you",
    "的", "了", "是", "在", "和", "也", "就", "都", "而", "与", "或", "把", "被",
    "有", "会", "要", "不", "这", "那", "个", "们", "上", "下", "中",
}

# 提问用语单独一组：它们**在语料里很稀有，所以 IDF 虚高**，会把「XX 是什么意思」
# 这类小标题顶到第一名去（实测「20-F 是什么」就输给了「相似度38%是什么意思」）。
# 检索靠的是内容词，不是疑问词。
_STOP_QUESTION = {
    "什么", "是什", "么意", "意思", "是什么", "什么意思", "哪些", "哪个", "怎么",
    "如何", "多少", "可以", "是不", "是否", "为什", "请问", "一下", "介绍",
    # 「时候 / 几点 / 多久」这类时间疑问词同样会乱抢 ——
    # 「盘前盘后是什么时候」曾经被「财报什么时候出」抢走，就是靠 '时候' 两个字。
    "时候", "么时", "候出", "几点", "多久", "哪一", "什么时", "哪几",
}
_STOP |= _STOP_QUESTION

_LOCK = threading.Lock()
_CACHE: dict = {"mtime": None, "chunks": [], "df": {}, "avg_len": 0.0, "n": 0}


def tokenize(text: str) -> list[str]:
    """
    中英文混合切分（零依赖）。

    英文按词；中文没有分词器（本机未装 jieba），用**二元切分**：
    「风险因素」→ 风险 / 险因 / 因素，另外补一个整串，便于命中固定短语。
    二元切分对中文检索是个很稳的近似，代价只是索引稍大。
    """
    t = (text or "").lower()
    toks: list[str] = [w for w in _ASCII.findall(t) if w not in _STOP]

    for run in _CJK.findall(t):
        if len(run) == 1:
            if run not in _STOP:
                toks.append(run)
            continue
        toks.extend(run[i : i + 2] for i in range(len(run) - 1))
        toks.append(run)                      # 整串也给一份，短语命中更准

    return [w for w in toks if w not in _STOP]


def _split_chunks(text: str, doc: str) -> list[dict]:
    """
    按二级标题（##）切块。块的粒度选在「一节一个完整意思」这一层：

      · 切太细（按句）→ 命中后引用出来是断章取义的一句话
      · 切太粗（按文件）→ 一段里混了太多主题，检索分不出重点，也没法引用

    `##` 一级的小节正好既是独立意思，又能单独引用。
    """
    lines = text.splitlines()
    title = ""
    for ln in lines:
        if ln.startswith("# "):
            title = ln[2:].strip()
            break

    chunks: list[dict] = []
    cur_head: str | None = None
    buf: list[str] = []

    def flush() -> None:
        if cur_head is None:
            return
        body = "\n".join(buf).strip()
        if not body:
            return
        chunks.append(
            {
                "doc": doc,
                "title": cur_head,
                "text": body,
                # 标题一起进索引：用户往往直接说「20-F 是什么」，
                # 而答案的小节标题里恰好就有这个词
                "search_text": f"{title} {cur_head}\n{body}",
            }
        )

    for ln in lines:
        if ln.startswith("## "):
            flush()
            cur_head = ln[3:].strip()
            buf = []
        elif ln.startswith("# "):
            continue
        else:
            buf.append(ln)
    flush()
    return chunks


def _newest_mtime() -> float:
    """KB 目录里最新一次改动。目录不存在时返回 0。"""
    newest = 0.0
    if KB_DIR.exists():
        for path in KB_DIR.glob("*.md"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    return newest


def _build() -> None:
    """扫描 KB 目录，重建索引。"""
    chunks: list[dict] = []
    newest = 0.0
    if KB_DIR.exists():
        for path in sorted(KB_DIR.glob("*.md")):
            try:
                mtime = path.stat().st_mtime
                newest = max(newest, mtime)
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            chunks.extend(_split_chunks(text, path.name))

    for i, ch in enumerate(chunks):
        ch["id"] = i
        # 标题的权重放大：用户问的往往就是标题那件事（「前复权」），
        # 而正文里可能只顺带提了一句。不放大就会被一段又长又泛的正文压过去。
        ch["tokens"] = tokenize(ch["text"]) + tokenize(ch["title"]) * 3
        ch["len"] = len(ch["tokens"])
        ch["title_tokens"] = set(tokenize(ch["title"]))

    df: dict[str, int] = {}
    for ch in chunks:
        for tok in set(ch["tokens"]):
            df[tok] = df.get(tok, 0) + 1

    _CACHE.update(
        {
            "mtime": newest,
            "chunks": chunks,
            "df": df,
            "n": len(chunks),
            "avg_len": (sum(c["len"] for c in chunks) / len(chunks)) if chunks else 0.0,
        }
    )


# 两次目录 mtime 探测之间的最小间隔 —— 不是性能优化，而是**正确性**要求：
# 分词语料放大三倍重建一次是几十毫秒，如果每个请求都白扫一遍，
# 高频问答时这一项会变成最慢的一环。2 秒的粒度对「改文档」这个动作完全够用。
_REBUILD_MIN_GAP = 2.0
_last_check = 0.0


def _ensure() -> None:
    """
    确保索引可用，并且**与磁盘上的文档一致**。

    这里踩过一个坑：原先只写 `if not _CACHE["chunks"]: _build()`，
    于是索引在进程第一次用到时建完就再也不会更新 —— 而 docstring 上写的是
    「文件改了就重建（按 mtime 判断）」。两者不一致的后果很隐蔽：
    往 docs/kb 里加了一份新文档、问相关问题，agent 答得还是老一套，
    看上去像「检索不管用」，实际上要重启进程才生效。

    现在每次调用对一个**便宜**的事实做检查（目录里最新的 mtime），
    变了才重建。检查本身是十几次 stat，比一次 BM25 打分便宜得多；
    再加 `_REBUILD_MIN_GAP` 兜住高频请求。
    """
    global _last_check
    with _LOCK:
        now = time.monotonic()
        if _CACHE["chunks"] and now - _last_check < _REBUILD_MIN_GAP:
            return
        _last_check = now
        if not _CACHE["chunks"] or _newest_mtime() != _CACHE["mtime"]:
            _build()


def reload() -> None:
    """强制重建（测试用）。"""
    global _last_check
    with _LOCK:
        _CACHE["chunks"] = []
        _last_check = 0.0
    _ensure()


def stats() -> dict:
    _ensure()
    return {
        "docs": len({c["doc"] for c in _CACHE["chunks"]}),
        "chunks": _CACHE["n"],
        "terms": len(_CACHE["df"]),
        "dir": str(KB_DIR),
    }


def search(query: str, top_k: int = 3) -> list[dict]:
    """
    检索最相关的若干块，按 BM25 打分降序。

    分数之外还返回 `matched`（命中了哪些词），排查「为什么它答偏了」时有用 ——
    检索类问题最难查的就是「关键词没命中所以捞错了段落」。
    """
    _ensure()
    chunks = _CACHE["chunks"]
    if not chunks or not (query or "").strip():
        return []

    q_tokens = tokenize(query)
    if not q_tokens:
        return []

    df = _CACHE["df"]
    n = _CACHE["n"]
    avg_len = _CACHE["avg_len"] or 1.0

    scored: list[dict] = []
    for ch in chunks:
        tf: dict[str, int] = {}
        for tok in ch["tokens"]:
            tf[tok] = tf.get(tok, 0) + 1

        score = 0.0
        matched: list[str] = []
        for tok in set(q_tokens):
            f = tf.get(tok, 0)
            if not f:
                continue
            idf = math.log(1 + (n - df.get(tok, 0) + 0.5) / (df.get(tok, 0) + 0.5))
            denom = f + _K1 * (1 - _B + _B * ch["len"] / avg_len)
            score += idf * (f * (_K1 + 1)) / denom
            matched.append(tok)

        # 标题命中额外加分。纯靠词频打不过「正文里多提了一次同义词」的情况 ——
        # 实测「盘前盘后报价几点」会输给一条正文里提了「盘前盘后」和「报价」的
        # 长段落，而真正讲盘前盘后的小节标题反而不含「报价」两个字。
        # 查询词出现在**小节标题**里，比出现在正文里更能说明「这条就是答案」。
        title_hits = len(set(q_tokens) & ch["title_tokens"])
        if title_hits:
            score += _TITLE_BONUS * title_hits

        if score > 0:
            scored.append({**ch, "score": round(score, 4), "matched": sorted(matched)})

    scored.sort(key=lambda c: -c["score"])
    return scored[:top_k]


def answer_snippet(query: str, top_k: int = 1) -> str | None:
    """直接拿最相关的那块正文，供确定性回答使用。"""
    hits = search(query, top_k=top_k)
    return hits[0]["text"] if hits else None
