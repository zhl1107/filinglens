"""Resolve the scope of a question independently of the chart currently on screen."""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def question_today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def earnings_range(question: str, today: date | None = None) -> tuple[date, date] | None:
    """Explicit dates stay in their stated year; unspecified years use the current year."""
    today = today or question_today()
    q = question.strip()
    dates = re.findall(r"\d{4}-\d{1,2}-\d{1,2}", q)
    if dates:
        parsed = [date(*map(int, value.split("-"))) for value in dates[:2]]
        return parsed[0], parsed[-1]
    if "明天" in q:
        return (today + timedelta(days=1),) * 2
    if "今天" in q or "今日" in q:
        return today, today
    if any(word in q for word in ("本周", "这周", "下周")):
        start = today - timedelta(days=today.weekday())
        if "下周" in q:
            start += timedelta(days=7)
        return start, start + timedelta(days=6)
    month = None
    year = today.year
    if any(word in q for word in ("下个月", "下月")):
        month = today.month % 12 + 1
        year += today.month == 12
    elif any(word in q for word in ("本月", "这个月", "当月")):
        month = today.month
    else:
        match = re.search(r"(?:(\d{4})\s*年\s*)?(\d{1,2}|[一二三四五六七八九十]{1,3})\s*月", q)
        if match:
            if match[1]:
                year = int(match[1])
            value = match[2]
            chinese = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
                       "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}
            month = int(value) if value.isdigit() else chinese.get(value, 0)
            if "明年" in q:
                year = today.year + 1
            elif "去年" in q:
                year = today.year - 1
    if month is not None:
        start = date(year, month, 1)
        return start, start.replace(day=calendar.monthrange(year, month)[1])
    return None


def company_candidates(question: str, aliases: dict[str, str], intent_words: list[str]) -> list[str]:
    """Strip question vocabulary before searching names; don't search entire Chinese sentences."""
    q = question
    for word in sorted(aliases, key=len, reverse=True):
        q = re.sub(re.escape(word), " ", q, flags=re.I)
    noise = intent_words + [
        "帮我", "请问", "请查", "查一下", "查询", "告诉我", "看看", "一下", "比较", "对比",
        "分别", "和", "与", "以及", "还有", "的", "现在", "最近", "最新", "上次", "下一次", "下次",
        "上季度", "这个季度", "季度", "今年", "去年", "这家", "这只", "这个", "股票", "公司", "情况", "表现",
        "多少", "什么时候", "什么时候发布", "什么时候公布", "如何", "怎么样", "哪些", "什么", "有没有",
        "有", "出", "了", "吗", "呢", "是", "在", "要", "我", "想知道", "业绩报告", "公告",
        # 下面这些是「给个明确建议」这类**请求句式**里的碎片。
        # 不加的话，「英伟达这股票可以买吗？给我个明确建议」在删掉「给我」之后
        # 会剩下「个明确建议」，被当成一家公司去检索，检索不到就判「没有唯一识别出公司」，
        # **整个问题被否决** —— 而英伟达其实早就认出来了。实测（2026-10-20）复现。
        "个", "明确", "建议", "观点", "看法", "意见", "结论", "判断", "推荐", "推荐下",
        "值不值得", "能不能", "可不可以", "该不该", "适不适合", "好不好", "行不行",
        "分析", "评估", "评价", "点评", "讲讲", "说说", "介绍", "解释",
        "please", "compare", "versus", " vs ", " and ", "what", "when", "how", "the", "is", "of",
        "does", "did", "for", "its", "report", "reporting", "quarter", "quarterly", "latest", "next",
        "current", "will", "release", "announce", "about",
    ]
    for word in sorted(set(noise), key=len, reverse=True):
        if word.isascii():
            q = re.sub(r"(?<![A-Za-z])" + re.escape(word.strip()) + r"(?![A-Za-z])", " ", q, flags=re.I)
        else:
            q = q.replace(word, " ")
    values = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z][A-Za-z.&'-]*(?:\s+[A-Za-z][A-Za-z.&'-]*){0,3}", q)
    return list(dict.fromkeys(value.strip() for value in values if len(value.strip()) >= 2))[:4]
