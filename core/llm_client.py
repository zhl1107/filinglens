"""
四、大模型层（DeepSeek / 兼容 Chat Completions 的服务）

设计原则
--------
模型只做一件事：把非结构化的文字改动，变成结构化的性质判断。
  · 算术一律交给 Python，不让模型算
  · 强制 JSON 输出，字段固定，便于程序消费
  · 要求引用原文片段，便于人工复核
  · 任何失败都降级为「无 LLM 增强」，绝不影响主流程

通过页面「模型设置」保存本机配置，或使用 DEEPSEEK_API_KEY / FILINGLENS_LLM_* 环境变量。
"""

from __future__ import annotations

import json
import threading
import time

import requests
from core import model_config

TIMEOUT = 90
_STATE = threading.local()

# 变化性质枚举，模型只能从这里选
CHANGE_NATURES = {
    "NEW_RISK": "新增了一类风险",
    "INTENSIFIED": "原有风险被加重",
    "MITIGATED": "原有风险被减轻或弱化",
    "SCOPE_CHANGE": "适用范围、数字或期限等具体条件变了",
    "WORDING": "仅措辞调整，实质未变",
}


def is_available() -> bool:
    return model_config.public_status()["configured"]


def clear_error() -> None:
    _STATE.error = None


def last_error() -> str | None:
    return getattr(_STATE, "error", None)


def _request(config: dict, messages: list[dict], json_mode: bool = False,
             tools: list[dict] | None = None, max_tokens: int = 4096) -> dict:
    payload = {"model": config["model"], "messages": messages, "temperature": 0.2,
               "stream": False, "max_tokens": max_tokens}
    # DeepSeek now defaults to thinking mode. Use ordinary replies for bounded tool rounds.
    from urllib.parse import urlsplit
    if urlsplit(config["base_url"]).hostname == "api.deepseek.com":
        payload["thinking"] = {"type": "disabled"}
    if tools:
        payload.update(tools=tools, tool_choice="auto")
    elif json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Content-Type": "application/json"}
    if config["api_key"]:
        headers["Authorization"] = f"Bearer {config['api_key']}"
    response = requests.post(config["base_url"] + "/chat/completions", headers=headers,
                             json=payload, timeout=(10, TIMEOUT), allow_redirects=False)
    if response.status_code != 200:
        messages_by_code = {400: "模型或请求参数不受支持", 401: "API Key 无效或已过期",
                            402: "模型账户余额不足", 403: "服务拒绝访问", 404: "接口地址或模型名称不存在",
                            429: "调用频率或额度受限"}
        raise ValueError(messages_by_code.get(response.status_code, "模型服务暂时不可用")
                         + f"（HTTP {response.status_code}）。")
    try:
        choice = response.json()["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") in ("length", "content_filter", "aborted"):
            raise ValueError("模型回答被截断或中止，请缩小问题范围后重试。")
        if not isinstance(message, dict) or not (message.get("content") or message.get("tool_calls")):
            raise ValueError("模型没有返回有效回答或工具调用。")
        return message
    except (KeyError, IndexError, TypeError, requests.exceptions.JSONDecodeError) as exc:
        raise ValueError("模型服务返回了无法识别的响应格式。") from exc


def _chat(
    messages: list[dict],
    json_mode: bool = True,
    tools: list[dict] | None = None,
) -> dict | None:
    """
    调用已配置的模型，返回 message 对象（不是 content 字符串）。

    用 requests 而不是 openai SDK —— 后者本机有依赖问题。
    返回 message 而不是 content：带工具调用时，模型的意图在 `tool_calls` 里，
    content 往往是空的，只取 content 会把「它想调工具」这个事实丢掉。
    """
    clear_error()
    if not is_available():
        return None
    try:
        return _request(model_config.current(), messages, json_mode=json_mode, tools=tools)
    except (ValueError, OSError, requests.RequestException) as exc:
        _STATE.error = str(exc) if isinstance(exc, ValueError) else "模型连接失败或超时，请检查接口地址和网络。"
        return None


def test_connection(config: dict) -> dict:
    """Exercise both tool selection and the follow-up answer, without financial data."""
    started = time.monotonic()
    probe = {"type": "function", "function": {"name": "connection_probe", "description": "连接测试",
             "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}}}
    messages = [{"role": "user", "content": "请调用 connection_probe 工具，value 填 filinglens-ok；不要直接回答。"}]
    try:
        first = _request(config, messages, tools=[probe], max_tokens=256)
        calls = first.get("tool_calls") or []
        if len(calls) != 1 or calls[0].get("function", {}).get("name") != "connection_probe":
            raise ValueError("模型可以连接，但没有正确调用工具；请选择支持工具调用的模型。")
        if json.loads(calls[0]["function"].get("arguments", "{}")) != {"value": "filinglens-ok"}:
            raise ValueError("模型工具调用参数验证失败。")
        messages += [first, {"role": "tool", "tool_call_id": calls[0]["id"], "content": '{"ok":true}'}]
        final = _request(config, messages, max_tokens=256)
        if not (final.get("content") or "").strip() or final.get("tool_calls"):
            raise ValueError("模型没有完成工具结果后的回答。")
        return {"ok": True, "model": config["model"], "tool_calling": True,
                "elapsed_ms": int((time.monotonic() - started) * 1000)}
    except (ValueError, KeyError, TypeError, OSError, requests.RequestException) as exc:
        return {"ok": False, "error": str(exc) if isinstance(exc, ValueError) else "模型连接失败或超时，请检查接口地址和网络。"}


def _chat_text(messages: list[dict], json_mode: bool = True) -> str | None:
    """只要文字的老接口（既有调用方都在用这个）。"""
    msg = _chat(messages, json_mode=json_mode)
    return msg.get("content") if msg else None


# ---------- 单条改动的性质判定 ----------


def classify_changes(pairs: list[dict], ticker: str, max_items: int = 15) -> list[dict]:
    """
    批量判定「修改过的段落」的变化性质。

    pairs 是 filing_diff 输出的 modified 列表（含 old_text / new_text）。
    只取改动最大的前 max_items 条，控制 token 与耗时。
    """
    if not is_available() or not pairs:
        return []

    selected = pairs[:max_items]
    blocks = []
    for idx, p in enumerate(selected, start=1):
        blocks.append(
            f"【第 {idx} 条】\n"
            f"上一期：{p['old_text'][:1200]}\n"
            f"本期：{p['new_text'][:1200]}"
        )
    body = "\n\n".join(blocks)

    system = (
        "你是美股财报披露变化分析助手。你只做判断，不做任何计算。"
        "必须严格输出 JSON，不要输出任何解释性文字。"
    )
    user = f"""下面是 {ticker} 两期 10-K 风险因素中「内容有改动」的段落对照。

请对每一条判断变化性质，并用一句中文说明改了什么。

变化性质只能从以下五项中选择：
- NEW_RISK：新增了一类风险
- INTENSIFIED：原有风险被加重
- MITIGATED：原有风险被减轻或弱化
- SCOPE_CHANGE：适用范围、数字或期限等具体条件变了
- WORDING：仅措辞调整，实质未变

输出 JSON，格式为：
{{"changes": [{{"index": 1, "nature": "五项之一", "summary": "一句中文说明", "quote": "最能体现变化的英文原文片段，20 词以内"}}]}}

只输出 JSON。

{body}"""

    raw = _chat_text(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
    )
    if not raw:
        return []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []

    changes = data.get("changes") or []
    out: list[dict] = []
    for item in changes:
        try:
            idx = int(item.get("index", 0))
        except (TypeError, ValueError):
            continue
        if not (1 <= idx <= len(selected)):
            continue
        nature = str(item.get("nature", "")).strip().upper()
        out.append(
            {
                "index": idx,
                "nature": nature,
                "nature_label": CHANGE_NATURES.get(nature, "未分类"),
                "summary": str(item.get("summary", "")).strip(),
                "quote": str(item.get("quote", "")).strip(),
            }
        )
    return out


# ---------- 整体总览 ----------


def overall_summary(ticker: str, form: str, stats: dict, classified: list[dict]) -> str | None:
    """给整份差异生成一段中文总览。"""
    if not is_available():
        return None

    nature_count: dict[str, int] = {}
    for c in classified:
        label = c["nature_label"]
        nature_count[label] = nature_count.get(label, 0) + 1
    nature_text = "、".join(f"{k} {v} 条" for k, v in nature_count.items()) or "未作性质判定"

    system = "你是美股财报披露变化分析助手。只做归纳，不做推测，不编造原文里没有的信息。"
    user = f"""以下是 {ticker} 最新一期 {form} 风险因素相对上一期的变化统计：

- 上期段落数：{stats['old_total']}
- 本期段落数：{stats['new_total']}
- 新增段落：{stats['added']} 条
- 删除段落：{stats['removed']} 条
- 内容有改动：{stats['modified']} 条
- 实质未变：{stats['unchanged']} 条
- 变化性质分布：{nature_text}

请用 2~3 句中文概括这次披露变化最值得注意的地方。
不要评价股价，不要给投资建议，只描述披露本身的变化。
直接输出文字，不要 JSON。"""

    raw = _chat_text(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        json_mode=False,
    )
    return raw.strip() if raw else None


def chat_tools(messages: list[dict], tools: list[dict]) -> dict | None:
    """
    带工具定义的一轮对话，返回原始 message（可能含 tool_calls）。

    只负责「问模型下一步干什么」，**不执行工具** —— 执行放在 core/agent.py，
    因为「模型想做什么」和「我们允许做什么」必须分开：模型可以请求任何工具，
    但是不是真的调、拿到结果怎么用，由 agent 那一层说了算。
    """
    return _chat(messages, tools=tools)
