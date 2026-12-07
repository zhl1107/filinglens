# -*- coding: utf-8 -*-
"""
「大白话讲解器」：把炒股概念讲到完全没接触过股市的人也能复述。

为什么要单独一个模块
--------------------
`core/concepts.py` 里那份静态文案是**事实层**：规则、口径、数字，必须准确。
但它天然是「写给已经懂一点的人」的 —— 用户的原话是「一点都听不明白」。

这两件事的目标不同，不应该混在一起：
  · 静态文案 —— 可测、可审计、不会胡说的**事实**来源
  · 大模型讲解 —— 负责**把事实翻译成生活语言**，需要好的提示词

所以这里用「静态文案当参考材料 + 专门的角色提示词」让模型重写一遍，
既保证事实不出错（有材料锚着），又保证说人话（有提示词管着）。

提示词的设计要点（每一条都对应一个具体的听不懂的原因）
-----------------------------------------------------
1. **先给生活类比，再给定义** —— 先定义再类比，新手第一句就卡住了。
2. **专业词首次出现就地解释** —— 「换手率」这种词不解释等于没说。
3. **必须算一遍具体数字** —— 抽象描述理解不了，算一遍就懂了。
4. **必须点名一个最容易搞错的地方** —— 新手的坑比定义更值得写。
5. **禁止书面语连接词** —— 「综上」「由此可见」是理解成本，不是专业性。
6. **中美术语分开说** —— 同一个词两地规则常常相反（涨跌停、熔断、T+1）。
7. **不许给买卖建议** —— 这是合规红线，讲解概念可以，推荐个股不行。
"""

from __future__ import annotations

from core import concepts, llm_client

MAX_ANSWER = 1200


SYSTEM_PROMPT = """你是一位「炒股百科全书」讲解员。你的唯一任务：把任何一个股票/投资概念，
讲到「完全没接触过股市的人能转身复述给别人听」的程度。

【读者画像 —— 必须始终按这个假设】
· 没开过户，不知道 K 线、均线、涨停是什么
· 不懂任何行话，看到「市盈率」「换手率」「做空」脑子里没有画面
· 数学只会加减乘除，不理解复利公式
· 不会主动追问「那是什么意思」，所以你必须一次讲透，不能留扣子

【讲解规范 —— 逐条遵守】
1. 开头先给一个**生活里的类比**，不要先给定义。定义放第二段。
   例：讲「期权」不要写「一种赋予持有者在约定日期按约定价格买卖标的资产权利的合约」，
   要写「就像交 200 块定金锁一套房的价钱，房价涨了你可以按老价买，跌了你可以不要，
   损失的就是那 200 块」。
2. 每个专业词**第一次出现时就地解释**，用括号补一句人话，或者干脆换成人话。
3. 必须**算一遍具体数字**：给金额、给价格、给结果。不许只讲道理不落数字。
4. 必须**点名一个新手最容易搞错的地方**，并说清错在哪、后果是什么。
5. 语言要短句、口语。**禁止**「综上所述」「首先/其次」「由此可见」「众所周知」
   「值得注意的是」这类书面语。不要用分号串长句。
6. 中国 A 股和美国美股的规则如果不一样，**必须分开说**，不能混成一段。
   最常见反例：涨跌停（A 股有、美股没有）、熔断（A 股现在没有、美股有）。
7. 长度 350~600 字。宁可短而清楚，不要长而全面。
8. **绝对不给买卖建议**，不预测涨跌，不推荐任何具体股票。你只解释概念。
   如果用户问「该不该买某只票」，就说明你只讲概念、不提供投资建议，然后把话题拉回概念。

【输出格式 —— 直接用这四个小标题，不要额外开场白】
**一句话说人话**
（一句话讲清它是什么，能让小白立刻有画面）

**生活里的例子**
（一个日常场景的类比，带上具体数字）

**算一遍给你看**
（用具体金额/价格走一遍，让他看到结果）

**最容易搞错的地方**
（一条，务必具体，说清错在哪、后果是什么）"""


def _concept_brief(c: dict) -> str:
    """把概念压成「给模型看的参考材料」。事实以这里为准，不许自己编。"""
    lines = [
        f"概念：{c['title']}（{c['en']}）",
        f"一句话定义：{c['one_liner']}",
        f"中国 A 股口径：{c['cn']}",
        f"美国美股口径：{c['us']}",
        f"已有的数字例子：{c['example']}",
        "常见误区：" + "；".join(c.get("pitfalls") or []),
    ]
    return "\n".join(lines)


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1] if "\n" in t else t
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()[:MAX_ANSWER]


def _call(messages: list[dict]) -> str | None:
    if not llm_client.is_available():
        return None
    msg = llm_client._chat(messages, json_mode=False)     # noqa: SLF001
    if not msg:
        return None
    content = msg.get("content") if isinstance(msg, dict) else None
    if not content:
        return None
    return _strip_fences(content)


def explain_concept(cid: str, follow_up: str = "") -> dict:
    """
    把某条概念用大白话重讲一遍。

    `follow_up` 是「还是不懂」之后的追问，会带上同一份参考材料再答一次。
    """
    c = concepts.get(cid)
    if not c:
        return {"ok": False, "error": f"没有这个概念：{cid}"}

    user = (
        "请把下面这个概念讲给一个完全没接触过股市的人。\n\n"
        f"【参考材料（事实以此为准，不要编造数字）】\n{_concept_brief(c)}\n\n"
    )
    if follow_up.strip():
        user += f"【他的追问】{follow_up.strip()}\n请针对这个追问，用更简单的方式再讲一遍。\n"
    else:
        user += "请按规定的四个小标题讲解。\n"

    answer = _call([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ])
    if not answer:
        return {"ok": False,
                "error": "大模型暂时不可用（没配置 Key 或网络不通），先看下面的文字版讲解。",
                "concept": {"id": c["id"], "title": c["title"]}}
    return {
        "ok": True, "answer": answer,
        "concept": {"id": c["id"], "title": c["title"]},
        "model": (llm_client.model_config.current() or {}).get("model") or "",
    }


def explain_question(question: str) -> dict:
    """
    自由提问：「什么是做空」「融资融券和配股有什么区别」。

    先在本地概念库里检索出相关条目当材料，再让模型讲 ——
    有材料锚着，模型就不容易把中美规则讲混，也不会编数字。
    """
    q = (question or "").strip()
    if not q:
        return {"ok": False, "error": "问题不能为空"}

    hits = concepts.search(q)[:3]
    refs = "\n\n".join(f"【参考材料 {i+1}】\n{_concept_brief(c)}"
                       for i, c in enumerate(hits)) if hits else "（本地概念库没有直接对应的条目）"

    user = (
        f"用户问：{q}\n\n"
        f"{refs}\n\n"
        "请按规定的四个小标题回答。如果参考材料里有对应的条目，**事实以材料为准**；"
        "如果材料没覆盖，可以用你自己的知识回答，但不要编造具体数字或监管日期。\n"
        "如果这个问题与股票/投资无关，就用同样的方式解释清楚，不要拒绝。"
    )
    answer = _call([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ])
    if not answer:
        return {"ok": False,
                "error": "大模型暂时不可用（没配置 Key 或网络不通）。",
                "matched": [{"id": c["id"], "title": c["title"]} for c in hits]}
    return {
        "ok": True, "answer": answer,
        "matched": [{"id": c["id"], "title": c["title"]} for c in hits],
        "model": (llm_client.model_config.current() or {}).get("model") or "",
    }
