"""
六、客服 agent 的工具层 —— 每个工具都返回「真数据 + 来源 + 时间戳」

这一层存在的理由
----------------
大模型最大的毛病不是「不会说话」，而是**会说话但没数据也照样说**。
一个股票问答机器人如果靠模型自己的记忆回答「NVDA 现在多少钱」，
答案是训练截止那天的数字，而且它会说得跟真的一样。

所以问答链路被切成两段：

    模型 = 只负责「把问题翻译成要调哪个工具」
    工具 = 只负责「去权威源取真值，并带上来源和时间」

模型永远不产生数字，数字只从工具里出来。没有 Key 也不影响正确性 ——
只是少了「把问题翻译成工具调用」这一步，改用规则匹配（见 core/agent.py）。

每个工具统一返回这个信封
------------------------
    {
      "ok":      bool,      # 取数成功与否
      "tool":    str,
      "args":    {...},     # 实际用的参数（补全后的）
      "data":    {...},     # 结构化真值
      "text":    str,       # 给人看的现成一句话/一段话（数字已按单位格式化）
      "source":  str,       # 数据源
      "as_of":   str,       # 数据时刻
      "note":    str,       # 口径提示（预告可能改期、缓存命中、降级…）
    }

`text` 是特意冗余出来的：让**取数的那一方**负责格式化，
而不是让模型或前端去猜「这个数字是分还是元」。模型看不见单位，
只看见 217230，一问就会答错。

合规的硬边界（写在代码里，不靠提示词）
--------------------------------------
「这只股能不能买」这类问题**不是靠提示词让模型别说**，而是：
  · 知识库里有标准答法（docs/kb/03-常见问题.md），由项目给出固定回答
  · 工具层**不提供**任何买卖结论类数据 —— 连上游给的「1 年目标价」也不透出
    （见 get_profile 里的说明），从源头上就没有可用来给建议的材料
"""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests

from core import (analyst, diff_zh, filing_diff, http, kb, llm_client, market_clock,
                  news, quotes, xbrl)

# ---------------------------------------------------------------- 基础工具

# Nasdaq 的接口在国内直连不通，走 quotes 里那个（可配）代理
_PROXY = {"http": quotes.PROXY, "https": quotes.PROXY} if quotes.PROXY else None

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# 共用一个带连接池的会话。
#
# 这不是优化癖好，是这一个模块的**生死线**：扫财报日历要并发发几十个请求，
# 每次 requests.get() 都新建一条 TLS 连接，而这条连接是经过代理的，
# 光握手就要好几秒 —— 实测首只票 36 秒，其中绝大部分花在重复握手上。
# 换成 keep-alive 的连接池之后，同一个会话里的后续请求基本只剩一程往返。
_SESSION = requests.Session()
# 不读环境变量里的代理（沙箱会注入 HTTP_PROXY / HTTPS_PROXY，见 core/http.py）。
# 这个会话只打 Nasdaq，走的是上面显式指定的 _PROXY —— 关掉 trust_env 是为了
# 让行为确定：显式给的代理就是唯一会用的代理。
_SESSION.trust_env = False
_SESSION.mount(
    "https://",
    requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0),
)
_SESSION.mount(
    "http://",
    requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _envelope(tool: str, args: dict, source: str) -> dict:
    return {
        "ok": False,
        "tool": tool,
        "args": args,
        "data": {},
        "text": "",
        "source": source,
        "as_of": _now_iso(),
        "note": "",
    }


def money(v, digits: int = 2, cur: str = "$") -> str:
    """
    金额格式化。负号放在货币符号**前面**（-$4.07 而不是 $-4.07）——
    后者在中文语境里会被读成「负的美元符号」，是个很小但很扎眼的细节。
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    sign = "-" if f < 0 else ""
    return f"{sign}{cur}{abs(f):,.{digits}f}"


def pct(v, digits: int = 2) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    return f"{'+' if f >= 0 else ''}{f:.{digits}f}%"


def _num(v):
    """把 '$1,878,887,760,000' / '-1.84%' / 2.22 / 'N/A' 都变成 float 或 None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s or s.upper() in {"N/A", "NA", "--", "-"}:
        return None
    s = re.sub(r"[$,%\s]", "", s)
    try:
        return float(s)
    except ValueError:
        return None


# =====================================================================
# 六点一、Nasdaq（下次财报日期 / 公司概况）
# =====================================================================
#
# 为什么要专门做一层缓存和并行扫描
# --------------------------------
# Nasdaq 只提供「某一天有哪些公司发财报」的**按日**接口，没有「某公司哪天发财报」
# 的接口。想知道 NVDA 下次什么时候发财报，只能把未来几十个交易日**逐天问一遍**。
# 一次问答里串行发 30 个请求要几十秒，所以：
#   · 按日结果缓存 6 小时（同一天的数据重复问没有意义）
#   · 用**连接池**并发发（走代理时每次新建 TLS 连接要好几秒，这是主要开销）
#   · 从美东当天起按日期分批并发，命中即停，避免漏掉当天或更早的排期
#   · 「公司 → 下次财报日」的结论也缓存 6 小时

_NASDAQ_TTL = 6 * 3600
_CAL_LOCK = threading.Lock()
_CAL_CACHE: dict[str, tuple[float, list[dict]]] = {}      # 日期 -> (取数时刻, 行)
_NEXT_EARN_LOCK = threading.Lock()
_NEXT_EARN_CACHE: dict[str, tuple[float, dict]] = {}      # 代码 -> (取数时刻, 结果)

# Nasdaq 的日历覆盖未来约 1~2 个月，再远就没有了，扫更远只是白发请求
_CAL_HORIZON = 45


def _nasdaq_get(path: str, ticker_for_referer: str = "") -> dict | None:
    """访问 api.nasdaq.com。取不到就返回 None —— 这一层失败不该让整个问答挂掉。"""
    url = f"https://api.nasdaq.com/api/{path}"
    ref = (
        f"https://www.nasdaq.com/market-activity/stocks/{ticker_for_referer.lower()}"
        if ticker_for_referer
        else "https://www.nasdaq.com/market-activity/earnings"
    )
    try:
        r = _SESSION.get(
            url,
            headers={
                "User-Agent": _UA,
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://www.nasdaq.com",
                "Referer": ref,
            },
            timeout=20,
            proxies=_PROXY,
        )
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def _symbol_match(a: str, b: str) -> bool:
    """
    代码比对要容忍分隔符差异：Nasdaq 写 BRK.A，新浪/腾讯写 BRK-A 或 BRK_A。
    直接 == 会漏掉这类票。
    """
    norm = lambda s: (s or "").upper().replace(".", "-").replace("_", "-").strip()
    return bool(a) and norm(a) == norm(b)


def _calendar_day(d: date) -> list[dict]:
    return _calendar_day_result(d)[0]


def _calendar_day_result(d: date) -> tuple[list[dict], bool]:
    """An unavailable source is different from a valid empty calendar day."""
    key = d.isoformat()
    with _CAL_LOCK:
        hit = _CAL_CACHE.get(key)
    if hit and time.time() - hit[0] < _NASDAQ_TTL:
        return hit[1], True

    obj = _nasdaq_get(f"calendar/earnings?date={key}")
    if not isinstance(obj, dict):
        return [], False
    code = (obj.get("status") or {}).get("rCode")
    if code is not None and code != 200:
        return [], False
    data = obj.get("data")
    if data is None and code == 200:
        data = {"rows": []}
    if not isinstance(data, dict):
        return [], False
    if "rows" not in data or (data["rows"] is not None and not isinstance(data["rows"], list)):
        return [], False
    rows = data["rows"] or []
    rows = [r for r in rows if isinstance(r, dict)]
    with _CAL_LOCK:
        _CAL_CACHE[key] = (time.time(), rows)
    return rows, True


def get_earnings_calendar(start: str, end: str, limit: int = 80, tickers: list[str] | None = None) -> dict:
    """Cross-company earnings dates, with explicit coverage and incomplete-source reporting."""
    env = _envelope("get_earnings_calendar", {"start": start, "end": end, "limit": limit,
                                             "tickers": tickers or []}, "Nasdaq 财报日历")
    low, high = date.fromisoformat(start), date.fromisoformat(end)
    count = (high - low).days + 1
    if not 1 <= count <= 62 or not 1 <= int(limit) <= 200:
        env["text"] = "财报日历每次可查询 1–62 天、展示 1–200 条；请缩小日期范围。"
        return env

    # ★ 掐掉已经过去的日子。
    #
    # 「本月有哪些公司出财报」会被解析成 10-01~10-31，但今天已经是 21 号 ——
    # 前 20 天的财报**都已经发生**，摆出来对「接下来该关注谁」毫无用处，
    # 反而会把真正的重点（10/27 微软、10/28 谷歌）挤出展示名额。
    # 只在区间**跨越今天**时才裁剪；如果用户明确问的是整段过去（如「上个月」），
    # 保持原样照答。
    requested_start = start
    today = date.today()
    trimmed_past = False
    if low < today <= high:
        low = today
        trimmed_past = True
        count = (high - low).days + 1

    days = [low + timedelta(days=i) for i in range(count)]
    with ThreadPoolExecutor(max_workers=min(12, count)) as pool:
        results = list(pool.map(_calendar_day_result, days))

    # 失败的那几天再打一遍：11 天并发打 Nasdaq，实测偶发 1~8 天失败，
    # 而缺天的日历比慢几秒糟糕得多（用户会以为那天没有公司发财报）。
    retry_days = [d for d, (_, ok) in zip(days, results) if not ok]
    if retry_days:
        time.sleep(0.6)
        with ThreadPoolExecutor(max_workers=min(6, len(retry_days))) as pool:
            retried = list(pool.map(_calendar_day_result, retry_days))
        fixed = dict(zip((d.isoformat() for d in retry_days), retried))
        results = [fixed.get(d.isoformat(), r) for d, r in zip(days, results)]

    def _cap_num(raw) -> float:
        """`"$4,209,321,440,000"` → 4209321440000；解析不了就当 0。"""
        try:
            return float(str(raw or "").replace("$", "").replace(",", "").strip() or 0)
        except ValueError:
            return 0.0

    items, failed = [], []
    seen = set()
    for day, (rows, ok) in zip(days, results):
        if not ok:
            failed.append(day.isoformat())
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol or (tickers and not any(_symbol_match(symbol, t) for t in tickers)):
                continue
            identity = (day.isoformat(), symbol)
            if identity in seen:
                continue
            seen.add(identity)
            items.append({"date": day.isoformat(), "ticker": symbol, "name": row.get("name") or symbol,
                          "when": _WHEN_LABEL.get(row.get("time"), "未标注"),
                          "eps_forecast": row.get("epsForecast"),
                          "market_cap": _cap_num(row.get("marketCap")),
                          "source_url": f"https://www.nasdaq.com/market-activity/earnings?date={day.isoformat()}"})

    # ★ 展示名额必须**按天分配**，不能按天顺序取前 N 条。
    #
    # 原实现是 `items[:limit]`：一天动辄 90~219 家（实测 10/28 有 219 家），
    # 200 条的额度只够装下前两天，**10/23 之后一条都进不来**。
    # 用户看到的清单里没有 10/27 的 Visa、10/28 的微软谷歌、10/29 的亚马逊 —— 正是这个原因。
    #
    # 现在：每一天先按**市值从大到小**排（源站给了 marketCap），
    # 再按天轮流发名额，保证「区间内每一天都出现」，且大公司优先。
    by_day: dict[str, list[dict]] = {}
    for it in items:
        by_day.setdefault(it["date"], []).append(it)
    for lst in by_day.values():
        lst.sort(key=lambda x: x["market_cap"], reverse=True)

    order = [d.isoformat() for d in days if d.isoformat() in by_day]
    quota = int(limit)
    shown: list[dict] = []
    if order and quota > 0:
        cursor = {k: 0 for k in order}
        # 轮流从每天取下一个，直到用完名额或所有天都取空
        progressed = True
        while len(shown) < quota and progressed:
            progressed = False
            for k in order:
                if len(shown) >= quota:
                    break
                i = cursor[k]
                if i < len(by_day[k]):
                    shown.append(by_day[k][i])
                    cursor[k] = i + 1
                    progressed = True

    # 名额是按天轮流发的，所以 `shown` 里日期是交错的。展示前按
    # **日期 + 市值倒序** 重排一次，否则文字里会出现「10-21 / 10-22 / 10-21」
    # 这种把标题重复几十行的排版（读的人要疯，也白烧 token）。
    shown.sort(key=lambda x: (x["date"], -x["market_cap"]))

    env["ok"] = len(failed) < count
    per_day_total = {k: len(v) for k, v in by_day.items()}
    env["data"] = {
        "start": low.isoformat(), "end": end,
        "requested_start": requested_start,
        "trimmed_past": trimmed_past,
        "items": shown, "total": len(items), "shown": len(shown),
        "per_day": per_day_total,
        "failed_dates": failed, "complete": not failed,
        "truncated": len(items) > len(shown),
    }
    span = f"{low.isoformat()} 至 {end}"
    if not env["ok"]:
        env["text"] = f"无法获取 {span} 的财报日历；这不代表期间没有公司发财报。"
    elif shown:
        head = f"{span} 的财报日历：共 {len(items)} 条，展示 {len(shown)} 条（每天按市值优先）。"
        if trimmed_past:
            head += f"已按「只看今天及以后」处理，你原本问的是从 {requested_start} 起。"
        # 逐日先给一行「几家」，再列出该日的公司与市值 —— 让模型能说清
        # 「哪天最热闹」，而不是只知道总数。
        lines = []
        cur = None
        for it in shown:
            if it["date"] != cur:
                cur = it["date"]
                lines.append(f"{cur}（当天 {per_day_total.get(cur, 0)} 家）")
            cap = it["market_cap"]
            cap_txt = f" · 市值 ${cap / 1e8:,.0f} 亿" if cap else ""
            lines.append(f"  · {it['ticker']} · {it['name']} · {it['when']} · EPS 预期 {it['eps_forecast'] or '—'}{cap_txt}")
        env["text"] = head + "\n" + "\n".join(lines)
    else:
        env["text"] = f"在已成功读取的日历中，暂未查到 {span} 的匹配记录。"
    env["note"] = "来源为 Nasdaq 财报排期，可能改期；日期按源站日历，不是 SEC 已发布记录。"
    if failed:
        env["note"] += f"有 {len(failed)} 天取数失败，结果不完整，不可据此认定这些日期没有财报。"
    if len(items) > len(shown):
        env["note"] += f"当天公司很多，每天只展示市值靠前的若干家；完整名单可按单日再查（共 {len(items)} 条）。"
    return env


def _scan_calendar_result(ticker: str, days: list[date]) -> tuple[dict | None, list[str]]:
    """
    在给定日期列表里并行找这只票，命中就返回那一行（附上是哪天）。

    并发开到 16：这几天的接口是彼此独立的小请求，串行发 20 多个要几十秒，
    而用户是在对话框里等答案。实测把并发提上去之后，第一只票的耗时从 36 秒降到 10 秒内；
    后面的票因为按日结果已经缓存，基本是零点几秒。
    """
    if not days:
        return None, []
    with ThreadPoolExecutor(max_workers=min(16, len(days))) as pool:
        results = list(pool.map(_calendar_day_result, days))
    failed = [d.isoformat() for d, (_, ok) in zip(days, results) if not ok]
    for d, (rows, ok) in sorted(zip(days, results), key=lambda item: item[0]):
        if not ok:
            continue
        for r in rows:
            if _symbol_match(str(r.get("symbol") or ""), ticker):
                return {**r, "date": d.isoformat()}, failed
    return None, failed


def _scan_calendar(ticker: str, days: list[date]) -> dict | None:
    return _scan_calendar_result(ticker, days)[0]


_WHEN_LABEL = {
    "time-pre-market": "盘前",
    "time-after-hours": "盘后",
    "time-not-supplied": "未标注",
}


def _past_report_dates(table_rows: list[dict]) -> list[date]:
    """把 Nasdaq 返回的 '8/26/2026' 解析成 date，按时间升序。"""
    out: list[date] = []
    for r in table_rows:
        s = (r.get("dateReported") or "").strip()
        try:
            out.append(datetime.strptime(s, "%m/%d/%Y").date())
        except ValueError:
            continue
    return sorted(out)


def _order_probe_days(today: date, horizon: int, recent: list[date]) -> list[date]:
    """Include the US calendar's current day and choose the earliest published date.

    Historical estimates must not make a later event hide an earlier announcement.
    The recent argument remains for callers using the original helper signature.
    """
    return [
        today + timedelta(days=i)
        for i in range(horizon + 1)
        if (today + timedelta(days=i)).weekday() < 5
    ]


def get_next_earnings(ticker: str, use_cache: bool = True) -> dict:
    """
    下一次财报日期（Nasdaq 预告）+ 最近几次实际发布日（Nasdaq 历史）。

    必须说清的两件事，都写进 note 里：
      1. 「下次」是**网站预告**，不是 SEC 数据；SEC 只有已提交的报告。
      2. 公司可能改期。越远的日期越查不到 —— 查不到就说查不到，**不按去年同期去猜**。
    """
    ticker = (ticker or "").upper().strip()
    env = _envelope("get_next_earnings", {"ticker": ticker}, "nasdaq")
    now_ny = market_clock.now_ny()
    today = now_ny.date() if now_ny else datetime.now(timezone.utc).date()

    with _NEXT_EARN_LOCK:
        hit = _NEXT_EARN_CACHE.get(ticker)
    if (use_cache and hit and time.time() - hit[0] < _NASDAQ_TTL
            and hit[1].get("data", {}).get("calendar_date") == today.isoformat()):
        cached = dict(hit[1])
        age_min = int((time.time() - hit[0]) // 60)
        # 用句号接而不是再套一层括号 —— 原文里已经有括号了，嵌套括号读起来费劲
        cached["note"] = f"{cached.get('note', '')} 本会话缓存，{age_min} 分钟前查过。"
        cached["cached"] = True
        return cached

    # 历史发布日用于展示，并排除当天已确认发布的排期。
    recent: list[dict] = []
    past_dates: list[date] = []
    obj = _nasdaq_get(f"company/{ticker}/earnings-surprise", ticker_for_referer=ticker)
    table = ((obj or {}).get("data") or {}).get("earningsSurpriseTable") or {}
    table_rows = table.get("rows") or []
    for r in table_rows[:6]:
        eps = _num(r.get("eps"))
        cons = _num(r.get("consensusForecast"))
        recent.append(
            {
                "quarter_ending": r.get("fiscalQtrEnd"),
                "reported": r.get("dateReported"),
                "eps": eps,
                "consensus_eps": cons,
                "surprise_pct": _num(r.get("percentageSurprise")),
            }
        )
    past_dates = _past_report_dates(table_rows)

    weekdays = _order_probe_days(today, _CAL_HORIZON, past_dates)
    if today in past_dates:
        weekdays = [d for d in weekdays if d != today]

    # 分波探测，命中即停；命中的越早，发出去的请求越少
    nxt = None
    probed = 0
    failed_dates: list[str] = []
    chunk = 16
    try:
        for i in range(0, len(weekdays), chunk):
            part = weekdays[i : i + chunk]
            probed += len(part)
            nxt, failed = _scan_calendar_result(ticker, part)
            failed_dates.extend(failed)
            if nxt:
                break
    except Exception:
        traceback.print_exc()
        failed_dates.extend(d.isoformat() for d in weekdays if d.isoformat() not in failed_dates)

    data: dict = {"next": None, "recent": recent, "probed_days": probed,
                  "calendar_date": today.isoformat(), "calendar_timezone": "America/New_York",
                  "failed_dates": sorted(set(failed_dates)), "calendar_complete": not failed_dates}

    if nxt:
        d = nxt["date"]
        data["next"] = {
            "date": d,
            "source_url": f"https://www.nasdaq.com/market-activity/earnings?date={d}",
            "weekday": "一二三四五六日"[date.fromisoformat(d).weekday()],
            "when": _WHEN_LABEL.get(nxt.get("time") or "", "未标注"),
            "eps_forecast": _num(nxt.get("epsForecast")),
            "fiscal_quarter_ending": nxt.get("fiscalQuarterEnding"),
            "last_year_reported": nxt.get("lastYearRptDt"),
            "last_year_eps": _num(nxt.get("lastYearEPS")),
            "num_estimates": _num(nxt.get("noOfEsts")),
            "market_cap": _num(nxt.get("marketCap")),
        }
        try:
            days_left = (date.fromisoformat(d) - today).days
        except ValueError:
            days_left = None
        data["days_until"] = days_left

        when = data["next"]["when"]
        eps = data["next"]["eps_forecast"]
        parts = [
            f"{ticker} 下一次财报预告在 {d}（周{data['next']['weekday']}",
            f"，{when}发布" if when != "未标注" else "",
            f"，还有 {days_left} 天" if days_left is not None else "",
            "）。",
            f"分析师预期 EPS {money(eps)}（{int(data['next']['num_estimates'])} 家机构）"
            if eps is not None and data["next"]["num_estimates"]
            else "",
        ]
        env["text"] = "".join(parts)
        env["note"] = "这是财经网站的**预告**，不是 SEC 数据；公司可能改期，越远的日期越不可靠。"
    else:
        env["text"] = (
            f"暂未查到 {ticker} 在未来 {_CAL_HORIZON} 天内的财报预告日期。"
            + (
                f"（最近一次实际发布是 {recent[0]['reported']}）"
                if recent and recent[0].get("reported")
                else ""
            )
        )
        env["note"] = (
            "不按去年同期去猜日期 —— 猜出来的日期是编的。"
            "公告通常在财报日前几天才挂出，临近时可以再问一次。"
        )

    if failed_dates:
        env["note"] = "部分日期查询失败，排期信息不完整；不能据此认定没有财报或已查到最近一次排期。"
        if not nxt:
            env["text"] = f"{ticker} 财报日历暂时查询失败，无法确认下次财报日期，请稍后重试。"

    env["ok"] = bool(nxt) or not failed_dates
    env["cached"] = False
    env["data"] = data

    if not failed_dates:
        with _NEXT_EARN_LOCK:
            _NEXT_EARN_CACHE[ticker] = (time.time(), dict(env))
    return env


def get_profile(ticker: str) -> dict:
    """
    公司概况与公开指标：全名、交易所、行业、市值、均量、52 周区间、昨收。

    **刻意不透出「1 年目标价」** —— Nasdaq 的 summaryData 里有 `OneYrTarget`
    这一列（例如 $315.00），但本项目对外的合规口径是不提供目标价（见
    docs/kb/03-常见问题.md）。券商目标价属于第三方观点而非公司事实，
    在一根不提供买卖建议的链路上把它单列出来，等于变相给了个「该涨到哪」的暗示。
    上游有这一列、我们不显示，是**有意的编辑选择**，不是漏了。
    """
    ticker = (ticker or "").upper().strip()
    env = _envelope("get_profile", {"ticker": ticker}, "nasdaq")
    data: dict = {}

    info = _nasdaq_get(f"quote/{ticker}/info?assetclass=stocks", ticker_for_referer=ticker)
    ib = (info or {}).get("data") or {}
    if ib:
        primary = ib.get("primaryData") or {}
        ks = ib.get("keyStats") or {}
        data.update(
            {
                "name": ib.get("companyName"),
                "exchange": ib.get("exchange"),
                "stock_type": ib.get("stockType"),
                "last": _num(primary.get("lastSalePrice")),
                "last_trade_date": primary.get("lastTradeTimestamp"),
                "volume": _num(primary.get("volume")),
                "week52_range": (ks.get("fiftyTwoWeekHighLow") or {}).get("value"),
                "market_status": ib.get("marketStatus"),
            }
        )

    summ = None
    for attempt in range(2):
        summ = _nasdaq_get(f"quote/{ticker}/summary?assetclass=stocks", ticker_for_referer=ticker)
        if ((summ or {}).get("data") or {}).get("summaryData"):
            break
        if attempt == 0:
            # Nasdaq 的 summary 端点实测会间歇性返回 200 但 body 为空/无 summaryData
            # （连续探测 4 次里失败 2 次）。行业、市值、均量全在这一个端点里，
            # 不重试的话用户会拿到一份「没有行业的公司概况」，而且**看不出缺了什么** ——
            # 以前就是安静的降级：text 里少一句，ok 依然是 True。
            time.sleep(0.4)
    sb = ((summ or {}).get("data") or {}).get("summaryData") or {}

    def sv(key):
        return (sb.get(key) or {}).get("value")

    if sb:
        data.update(
            {
                "sector": sv("Sector"),
                "industry": sv("Industry"),
                "market_cap": _num(sv("MarketCap")),
                "avg_volume": _num(sv("AverageVolume")),
                "share_volume": _num(sv("ShareVolume")),
                "prev_close": _num(sv("PreviousClose")),
                "dividend_yield": sv("Yield"),
            }
        )

    if not data:
        env["text"] = f"没取到 {ticker} 的公司概况（Nasdaq 接口没返回数据）。"
        env["note"] = "海外接口，需要走代理；也可能是这只票不在 Nasdaq 的覆盖范围内。"
        return env

    env["ok"] = True
    env["data"] = data
    bits = [
        f"{data.get('name') or ticker}",
        f"（{data.get('exchange')}）" if data.get("exchange") else "",
        f"，{data.get('sector')} / {data.get('industry')}"
        if data.get("sector") and data.get("industry")
        else "",
    ]
    if data.get("market_cap"):
        bits.append(f"，市值 {money(data['market_cap'], 0)}")
    if data.get("week52_range"):
        bits.append(f"，52 周区间 {data['week52_range']}")
    if data.get("avg_volume"):
        bits.append(f"，日均成交 {data['avg_volume'] / 1e6:.1f}M 股")
    env["text"] = "".join(bits) + "。"
    env["note"] = "来源 Nasdaq 公开行情页；市值与均量随价格变动。"
    if not sb:
        # 缺了就说缺了。行业 / 市值这些字段只在 summary 端点里，源站偶发不回，
        # 静默省略会让人以为「这家公司没有行业」，或者以为数据本来就这么点。
        env["note"] = (
            "来源 Nasdaq 公开行情页。这次行业 / 市值 / 均量那一块源站没返回"
            "（该端点是偶发性的），所以上面少了这几项 —— 稍后再问一次通常就有了。"
        )
        env["degraded"] = "nasdaq-summary"
    return env


# =====================================================================
# 六点二、报价与区间行情（本项目自己的行情层）
# =====================================================================


def get_quote(ticker: str) -> dict:
    """当前价格：常规收盘 + 盘前 / 盘后。日 K 不含当日那根，所以延长时段必须看这里。"""
    ticker = (ticker or "").upper().strip()
    env = _envelope("get_quote", {"ticker": ticker}, "sina")

    df = quotes.get_price_history(ticker, period="1y")
    anchor = float(df["close"].iloc[-1]) if not df.empty else None
    q = quotes.get_extended_quote(ticker, anchor_close=anchor)

    mkt = market_clock.market_state()
    next_open = market_clock.next_open_hint()

    if q.get("error") or not q.get("verified"):
        env["data"] = {"market": mkt, "next_open": next_open}
        env["text"] = (
            f"没取到 {ticker} 的可信报价"
            + (f"（{q.get('note')}）" if q.get("note") else "")
            + f"。当前美股状态：{mkt['label']}。"
        )
        env["note"] = "报价没过独立锚点校验时宁可不显示 —— 来路可疑的价格比没有更糟。"
        return env

    data = {
        "last": q.get("last"),
        "change": q.get("change"),
        "change_pct": q.get("change_pct"),
        "preclose": q.get("preclose"),
        "close_time": q.get("close_time"),
        "session": q.get("session"),
        "pre": q.get("pre"),
        "post": q.get("post"),
        "verified": q.get("verified"),
        "market": mkt,
        "next_open": next_open,
    }
    env["ok"] = True
    env["data"] = data

    lines = [
        f"{ticker} 最新收盘 {money(q.get('last'))}"
        f"（{pct(q.get('change_pct'))}，{money(q.get('change'))}）"
        f"，截至 {q.get('close_time') or '—'}（美东）。"
    ]
    if q.get("post"):
        b = q["post"]
        lines.append(
            f"盘后 {money(b.get('price'))}（{pct(b.get('change_pct'))}），{b.get('time') or ''}。"
        )
    if q.get("pre"):
        b = q["pre"]
        lines.append(
            f"盘前 {money(b.get('price'))}（{pct(b.get('change_pct'))}），{b.get('time') or ''}。"
        )
    lines.append(f"当前美股状态：{mkt['label']}。{next_open}")
    env["text"] = "".join(x for x in lines if x)
    env["note"] = "延长时段成交清淡、波动更大，价格参考价值低于常规时段。"
    return env


_PERIOD_LABEL = {
    "1m": "近 1 个月", "3m": "近 3 个月", "6m": "近 6 个月",
    "1y": "近 1 年", "2y": "近 2 年", "5y": "近 5 年", "max": "全部历史",
}


def get_price_range(ticker: str, period: str = "3m") -> dict:
    """区间涨跌：起止价、区间涨跌幅、区间高低温、均量。都是基于**前复权**日 K。"""
    ticker = (ticker or "").upper().strip()
    period = period if period in _PERIOD_LABEL else "3m"
    env = _envelope("get_price_range", {"ticker": ticker, "period": period}, "sina")

    prov: dict = {}
    df = quotes.get_price_history(ticker, period=period, provenance=prov)
    if df.empty:
        env["text"] = f"没取到 {ticker} 的行情数据。"
        env["note"] = "可能是代码不存在，或行情源暂时不可用。"
        return env

    first, last = df.iloc[0], df.iloc[-1]
    chg = float(last["close"]) - float(first["close"])
    chg_pct = (chg / float(first["close"]) * 100) if float(first["close"]) else 0.0
    avg_vol = float(df["volume"].mean()) if "volume" in df else None

    env["ok"] = True
    env["data"] = {
        "period": period,
        "period_label": _PERIOD_LABEL[period],
        "start_date": str(first["date"]),
        "end_date": str(last["date"]),
        "start_close": float(first["close"]),
        "end_close": float(last["close"]),
        "change": round(chg, 4),
        "change_pct": round(chg_pct, 3),
        "high": float(df["high"].max()),
        "low": float(df["low"].min()),
        "avg_volume": avg_vol,
        "bars": int(len(df)),
        "adjusted": "forward",       # 前复权
        "from_cache": bool(prov.get("from_cache")),
    }
    env["text"] = (
        f"{ticker} {_PERIOD_LABEL[period]}："
        f"{money(first['close'])} → {money(last['close'])}，"
        f"{pct(chg_pct)}；区间最高 {money(df['high'].max())}、最低 {money(df['low'].min())}，"
        f"日均成交 {avg_vol / 1e6:.1f}M 股。"
    )
    env["note"] = (
        "价格是**前复权**口径，专用于画图和算涨跌，不等于当时真实成交价；"
        f"最后一根日 K 是 {last['date']}（源站收盘后才写入当日那根）。"
    )
    return env


# =====================================================================
# 六点三、披露差异（本项目的内核，也最慢）
# =====================================================================
#
# 为什么要「后台跑 + 稍后再问」而不是同步等
# ----------------------------------------
# 首次分析一个 ticker 要拉两份年报原文并做逐句对齐，实测 30~90 秒。
# 问答如果同步等，前端就会白屏一分半 —— 用户只会以为它死了。
# 所以这里是：
#   · 已有缓存 → 立刻给结论
#   · 没有缓存 → 起一个后台线程去分析，**立刻**回一句「正在分析，约 30~90 秒，
#     稍后再问一次」，并带上前端差异清单在哪儿看
#   · 同一个 ticker 并发问多次只会起一个任务（去重）

_ANALYSIS_CACHE: dict[str, dict] = {}
_ANALYSIS_LOCK = threading.Lock()
_ANALYSIS_INFLIGHT: set[str] = set()


def _analysis_key(ticker: str, section: str, form: str | None, use_llm: bool) -> str:
    return f"{ticker}|{section}|{form or 'auto'}|{use_llm}"


def analyze_filing(
    ticker: str,
    section: str = "risk_factors",
    form: str | None = None,
    use_llm: bool = True,
) -> dict:
    """
    两期披露差异的完整结果（app.py 的 /api/diff 与本模块共用同一份缓存）。

    返回值恒为 dict，可以直接 jsonify：
      · 正常：差异统计 + added / removed / modified 明细
      · 软失败：{"error": 原因, "reason": "no_filing"}  ← 请求成功，只是这家没得比
    内部异常会抛出，由调用方决定转成 500。
    """
    from core import edgar_client

    ticker = (ticker or "").upper().strip()
    key = _analysis_key(ticker, section, form, use_llm)
    with _ANALYSIS_LOCK:
        hit = _ANALYSIS_CACHE.get(key)
    if hit is not None:
        from core import diff_reader
        return diff_reader.enrich(hit)

    pair, reason = edgar_client.get_latest_two(ticker, section=section, form=form)
    if pair is None:
        # 注意：缓存「没有可比年报」这个结论，否则每次提问都要重跑一遍 SEC 查询
        payload = {
            "error": reason,
            "ticker": ticker,
            "section": section,
            "reason": "no_filing",
        }
        with _ANALYSIS_LOCK:
            _ANALYSIS_CACHE[key] = payload
        return payload

    result = filing_diff.diff_texts(pair.old_text, pair.new_text)
    payload = result.to_dict()
    payload.update(pair.to_dict())
    payload["ticker"] = ticker
    payload["section"] = section

    for m in payload["modified"]:
        m["preview_old"] = filing_diff.preview(m["old_text"])
        m["preview_new"] = filing_diff.preview(m["new_text"])
        # 先铺一层规则生成的中文解释 —— 没配大模型 Key 的机器上，这块清单
        # 原来只有英文原文，用户看不懂。规则层只做「定位 + 定性 + 说清数字变化」，
        # 不假装能逐句翻译（原因见 core/diff_zh.py 的模块说明）。
        m.update(diff_zh.explain(m["old_text"], m["new_text"], m.get("similarity")))

    payload["summary"] = None
    payload["classified"] = []
    # 中文解释由谁生成：模型可用时会被下面覆盖成 llm，页面据此如实标注
    payload["zh_source"] = "rule"
    if use_llm and llm_client.is_available():
        classified = llm_client.classify_changes(payload["modified"], ticker, max_items=15)
        payload["classified"] = classified
        payload["summary"] = llm_client.overall_summary(
            ticker, pair.form, payload["stats"], classified
        )
        if classified:
            payload["zh_source"] = "llm"
        for c in classified:
            idx = c["index"] - 1
            if 0 <= idx < len(payload["modified"]):
                payload["modified"][idx]["nature"] = c["nature"]
                payload["modified"][idx]["nature_label"] = c["nature_label"]
                payload["modified"][idx]["nature_summary"] = c["summary"]
                payload["modified"][idx]["quote"] = c["quote"]
                payload["modified"][idx]["zh_source"] = "llm"

    from core import diff_reader
    diff_reader.enrich(payload)
    with _ANALYSIS_LOCK:
        _ANALYSIS_CACHE[key] = payload
    return payload


def cached_filing_analysis(ticker: str) -> dict | None:
    """只在**已经有缓存**时返回结果，绝不触发联网（供问答快速取数）。"""
    key = _analysis_key(ticker.upper(), "risk_factors", None, True)
    with _ANALYSIS_LOCK:
        return _ANALYSIS_CACHE.get(key)


def start_filing_analysis(ticker: str) -> bool:
    """后台起一个分析任务。已经在跑 / 已有缓存则返回 False。"""
    ticker = ticker.upper()
    key = _analysis_key(ticker, "risk_factors", None, True)
    with _ANALYSIS_LOCK:
        if key in _ANALYSIS_CACHE or key in _ANALYSIS_INFLIGHT:
            return False
        _ANALYSIS_INFLIGHT.add(key)

    def run():
        try:
            analyze_filing(ticker)
        except Exception:
            traceback.print_exc()
        finally:
            with _ANALYSIS_LOCK:
                _ANALYSIS_INFLIGHT.discard(key)

    threading.Thread(target=run, name=f"analysis-{ticker}", daemon=True).start()
    return True


def summarize_diff(payload: dict, max_items: int = 5) -> dict:
    """把差异结果压成「能直接讲给人听」的一小段（问答用，不是页面用）。"""
    if payload.get("reason") == "no_filing":
        return {"available": False, "reason": payload.get("error")}

    stats = payload.get("stats") or {}
    mods = payload.get("modified") or []
    natures: dict[str, int] = {}
    for m in mods:
        lbl = m.get("nature_label")
        if lbl:
            natures[lbl] = natures.get(lbl, 0) + 1

    highlights = []
    for m in mods[:max_items]:
        # filing_diff 里的 similarity 是 **0~1 的小数**（页面上乘 100 才显示成百分比）。
        # 这里换算成百分数并直接写进字段名 —— 因为这个量纲已经被搞错过一次：
        # 直接把 0.3548 拼上「%」输出成「相似度 0.3548%」，比真实值小了 100 倍。
        # 字段名带上 _pct，下一个用的人就不需要再去猜。
        sim = m.get("similarity")
        sim_pct = round(float(sim) * 100, 2) if isinstance(sim, (int, float)) else None
        highlights.append(
            {
                "similarity_pct": sim_pct,
                "nature": m.get("nature_label"),
                "summary": m.get("nature_summary"),
                "old_preview": m.get("preview_old") or filing_diff.preview(m.get("old_text", "")),
                "new_preview": m.get("preview_new") or filing_diff.preview(m.get("new_text", "")),
            }
        )

    # 两份文件的元信息由 edgar_client 提供，键名是 filing_old / filing_new
    # （各含 ticker / form / accession / filing_date / period），不是「older/newer」
    old_ref = payload.get("filing_old") or {}
    new_ref = payload.get("filing_new") or {}

    return {
        "available": True,
        "form": payload.get("form"),
        "older_filed": old_ref.get("filing_date"),
        "newer_filed": new_ref.get("filing_date"),
        "older_period": old_ref.get("period"),
        "newer_period": new_ref.get("period"),
        "older_accession": old_ref.get("accession"),
        "newer_accession": new_ref.get("accession"),
        "stats": stats,
        "nature_counts": natures,
        "highlights": highlights,
    }


def get_filing_changes(ticker: str) -> dict:
    """
    最近两期年报「风险因素」的差异。

    有缓存就回答；没有就起后台任务并如实说「正在分析、稍后再问」。
    这个「慢就承认慢」的设计比假装马上能答出来更重要。
    """
    ticker = (ticker or "").upper().strip()
    env = _envelope("get_filing_changes", {"ticker": ticker}, "sec-edgar")

    payload = cached_filing_analysis(ticker)
    if payload is None:
        started = start_filing_analysis(ticker)
        env["data"] = {"status": "running", "started": started}
        env["text"] = (
            f"正在分析 {ticker} 最近两期年报的风险因素差异，首次大约需要 30~90 秒"
            "（要拉两份原文并逐句对齐）。请过一会儿再问一次，"
            "或者直接在页面的「差异清单」里看结果。"
            if started
            else f"{ticker} 的差异分析已经在后台跑了，请稍后再问一次。"
        )
        env["note"] = "SEC 原文解析比较慢，这里不假装能秒回。"
        return env

    summary = summarize_diff(payload)
    if not summary["available"]:
        env["ok"] = True
        env["data"] = summary
        env["text"] = f"{ticker} 没有可比的两期年报：{summary['reason']}"
        env["note"] = "ETF/基金不提交 10-K/20-F；外国公司只报 20-F 不报 10-K。"
        return env

    env["ok"] = True
    env["data"] = summary
    st = summary["stats"]
    # 注意 as_of 全程只表示「这份数据是什么时候取的」，不表示业务日期。
    # 曾经把它改成「两份财报的提交日」，结果前端那行「取数于 2025-04-17 / 2026-0…」
    # 变成了一句错话 —— 同一个字段在不同工具里表示不同东西，是最难查的一类 bug。
    # 财报日期放在 text 和 data 里，字段语义保持一致。

    head = (
        f"{ticker} 最近两期 {summary.get('form')} 的风险因素对比"
        f"（{summary.get('older_filed')} → {summary.get('newer_filed')}）："
        f"段落 {st.get('old_total')} → {st.get('new_total')} 条，"
        f"新增 {st.get('added')} 条、删除 {st.get('removed')} 条、"
        f"内容有改动 {st.get('modified')} 条、基本没变 {st.get('unchanged')} 条。"
    )
    body = ""
    if summary["highlights"]:
        first = summary["highlights"][0]
        if first.get("similarity_pct") is not None:
            body = (
                f" 改动最大的一条（相似度 {first['similarity_pct']}%，越低改得越多）："
                f"旧「{first['old_preview'][:90]}」→ 新「{first['new_preview'][:90]}」。"
            )
    env["text"] = head + body
    env["note"] = (
        "披露变化本身是中性的，不等于利好或利空；新增一条风险也可能只是法务写得更谨慎。"
        "完整清单见页面「差异清单」卡片。"
    )
    return env


# =====================================================================
# 六点四、搜索与知识库
# =====================================================================


def search_symbols(keyword: str, limit: int = 8) -> dict:
    """按代码或公司名找美股代码。用户说「英伟达」时，先把问题里的公司名解析成 NVDA。"""
    keyword = (keyword or "").strip()
    env = _envelope("search_symbols", {"keyword": keyword, "limit": limit}, "eastmoney/sina")
    if not keyword:
        env["text"] = "没给关键词。"
        return env
    try:
        rows = quotes.search_stocks(keyword, limit=limit) or []
    except Exception as exc:
        env["text"] = f"搜索失败：{exc}"
        return env

    env["ok"] = True
    env["data"] = {"results": rows}
    if rows:
        top = rows[0]
        env["text"] = (
            f"「{keyword}」匹配到 {len(rows)} 个标的，最可能是 "
            f"{top.get('ticker')}（{top.get('name')}，{top.get('exchange') or '—'}）。"
        )
    else:
        env["text"] = f"没找到和「{keyword}」匹配的美股标的。"
    env["note"] = "按代码或名称匹配，中英文都能搜。"
    return env


def get_ranking(sort: str = "turnover", market: str = "", limit: int = 5, kind: str = "stock") -> dict:
    """美股排行榜。默认按**成交额**（按股数排会让仙股霸榜）。"""
    env = _envelope("get_ranking", {"sort": sort, "market": market, "limit": limit}, "eastmoney/sina")
    try:
        rows = quotes.get_stock_ranking(sort=sort, market=market, limit=limit, kind=kind) or []
    except Exception as exc:
        env["text"] = f"排行榜获取失败：{exc}"
        return env

    field = {"turnover": "turnover", "volume": "volume", "mktcap": "mktcap", "chg": "change_pct"}.get(
        sort, "turnover"
    )
    usable = any((r.get(field) or 0) > 0 for r in rows)
    label = quotes.RANK_SORTS.get(sort, sort)

    env["ok"] = True
    env["data"] = {"rows": rows, "metric_available": usable, "sort": sort, "label": label}
    if not usable:
        env["text"] = f"当前是非交易时段，源站没给{label}这一列，下面是源站原始顺序，不构成排名。"
        env["note"] = "休市时源站会把成交量/涨跌幅整列返回 0。"
    else:
        top = rows[:3]
        env["text"] = f"按{label}排名前三：" + "、".join(
            f"{r.get('ticker')}（{r.get('name', '')[:18]}）" for r in top
        ) + "。"
        env["note"] = f"按{label}排序，共 {len(rows)} 条。"
    return env


def get_market_status() -> dict:
    """
    美股现在是开盘还是休市、下次开盘还有多久。回答「现在能交易吗」用。
    """
    env = _envelope("get_market_status", {}, "local-clock")
    st = market_clock.market_state()
    nxt = market_clock.next_open_hint()
    env["ok"] = True
    env["data"] = {**st, "next_open": nxt}
    # 两句话直接贴着读会连成一串（「…收盘约 5 小时后开盘」），中间补个逗号
    tail = f"，{nxt}" if nxt else ""
    env["text"] = (
        f"美股当前状态：{st['label']}（美东 {st['ny_time']} {st['ny_zone']}）。"
        f"{st['note']}{tail}"
    )
    env["note"] = "按工作日 + 时段判断，不识别美股节假日；节假日的状态文案会不准。"
    return env


# 第二条命中的采纳门槛：分数达到第一名的这个比例就一起给出来。
#
# 为什么需要它：BM25 的 top-1 未必是用户想问的那一节。实测
# 「SaaS 该看什么指标」的 top-1 是「收入（Revenue）要看什么」（12.1 分），
# 真正讲 SaaS 指标的那一节以 9.9 分排第二 —— 只贴 top-1，回答就偏浅了；
# 排第三的「看 ETF 时要看什么」（9.0 分）则明显是噪声。
# 0.75 这个阈值正好把前者收进来、把后者挡出去。
#
# 同时也不能无限地补：把 top-3 全贴出来会变成「把文档倒给用户」，
# 客服回答的可读性反而下降。
_SECOND_HIT_RATIO = 0.75


def search_kb(query: str, top_k: int = 3) -> dict:
    """检索本地知识库（术语 / 本项目口径 / 常见问题）。"""
    env = _envelope("search_kb", {"query": query, "top_k": top_k}, "local-kb")
    hits = kb.search(query, top_k=top_k)
    env["ok"] = bool(hits)
    env["data"] = {
        "hits": [
            {"doc": h["doc"], "title": h["title"], "text": h["text"], "score": h["score"]}
            for h in hits
        ]
    }
    if hits:
        lines = [f"《{hits[0]['doc']}》→ {hits[0]['title']}：{hits[0]['text']}"]
        # 分数咬得很紧的第二条一起给 —— 那通常意味着「这一节和前一段一样相关」，
        # 而不是「算法选错了」。判据见上面 _SECOND_HIT_RATIO 的注释。
        if len(hits) > 1 and hits[1]["score"] >= hits[0]["score"] * _SECOND_HIT_RATIO:
            lines.append(f"《{hits[1]['doc']}》→ {hits[1]['title']}：{hits[1]['text']}")
        env["text"] = "\n".join(lines)
        env["note"] = "来自项目内置知识库（术语 / 口径 / 常见问题）。"
    else:
        env["text"] = "知识库里没找到相关词条。"
    return env


def get_news(ticker: str, limit: int = 10) -> dict:
    """
    取某只股票的公司事件与新闻。

    三个来源：SEC 8-K/6-K 的**法定事件条目**（最权威）、新浪美股频道（中文）、
    Nasdaq（英文）。

    工具层刻意只回「原文标题 + 来源 + 时间」，**不给摘要、不给倾向**。
    这一点必须在这一层守住：如果这里把新闻加工成一句「利好」，
    模型就会拿它当事实复述出去 —— 而这个项目的立场是
    「第三方观点不能混进事实栏」。模型拿到的只有标题，没有立场可抄。
    """
    env = _envelope("get_news", {"ticker": ticker, "limit": limit}, "sec+sina+nasdaq")
    ticker = (ticker or "").upper().strip()
    if not ticker:
        env["text"] = "缺少股票代码。"
        return env

    b = news.briefing(ticker, limit=max(1, min(int(limit or 10), 20)))
    env["ok"] = bool(b.get("ok"))
    env["data"] = {
        "items": b.get("items") or [],
        "counts": b.get("counts") or {},
        "errors": b.get("errors") or [],
    }

    lines: list[str] = []
    for it in (b.get("items") or [])[:6]:
        tag = "事件" if it.get("kind") == "事件" else "新闻"
        lines.append(f"[{tag}·{it.get('src', '')}] {it.get('time', '')} "
                     f"{it.get('title', '')}")
    if lines:
        env["text"] = "\n".join(lines)
        env["note"] = (f"以上为原文标题（来源计数 {b.get('counts')}）。"
                       "不做摘要、不做解读、不判断利好利空。"
                       "中文媒体的个股命中量天然偏低，英文那一路是主力。")
    else:
        env["text"] = f"{ticker} 近期没有取到公司事件或相关新闻。"
        env["note"] = ("「没有」可能是真的没有，也可能是这只票不在中文媒体的覆盖里 —— "
                       "不要把它解释成「没有消息面」。")
    return env


# =====================================================================
# 六点四、判断材料：财务基本面 与 第三方看法
# =====================================================================
#
# 这两个工具是「这只股票怎么样」这类问题的**材料来源**。
# 它们刻意分成两个工具、两个数据源，因为两类东西的分量完全不同：
#
#   get_financials   —— 公司自己在 SEC 申报的数字。**事实**，可核对。
#   get_analyst_view —— 券商分析师的看法汇总。**别人的观点**，会变、可能集体错。
#
# 合并成一个工具会让上层拼答案时忘了区分，于是「分析师平均目标价 324」
# 就会和「营收 2159 亿」并列成同一种东西输出 —— 而前者是别人的判断，
# 后者是公司披露的事实。这个项目最基本的立场就是这两者必须泾渭分明。


def get_financials(ticker: str, periods: int = 4) -> dict:
    """
    取营收 / 净利润 / 毛利 / 营业利润 / 研发，来自 SEC XBRL 原始申报。

    `periods` 控制年度与季度各给几期。默认 4 期——年度 4 期够看趋势，
    季度 4 期够看出同比与环比的方向。
    """
    env = _envelope("get_financials", {"ticker": ticker, "periods": periods},
                    "SEC XBRL（公司原始申报）")
    ticker = (ticker or "").upper().strip()
    if not ticker:
        env["text"] = "缺少股票代码。"
        return env

    n = max(1, min(int(periods or 4), 8))
    d = xbrl.get_financials(ticker)
    if not d.get("ok"):
        env["text"] = f"{ticker} 的财务数据没取到：{d.get('error')}"
        env["note"] = ("SEC XBRL 只覆盖在 SEC 申报的公司（10-K / 10-Q）。"
                       "ETF / 指数 / 只在 OTC 交易的标的没有这类申报。")
        return env

    annual = (d.get("annual") or [])[:n]
    quarterly = (d.get("quarterly") or [])[:n]

    env["ok"] = True
    env["data"] = {
        "annual": annual,
        "quarterly": quarterly,
        "cik": d.get("cik"),
        "latest_filed": d.get("latest_filed"),
        "missing": d.get("missing") or [],
        "cross_check": d.get("cross_check") or {},
    }

    L: list[str] = ["【年度】"]
    for r in annual:
        L.append(
            f"{r['period']}：营收 {xbrl.fmt_money(r['revenue'])}"
            f"（同比 {xbrl.fmt_pct(r['yoy_revenue'])}），"
            f"净利 {xbrl.fmt_money(r['net_income'])}"
            f"（同比 {xbrl.fmt_pct(r['yoy_net_income'])}），"
            f"净利率 {xbrl.fmt_pct(r['net_margin'])}"
        )
    if quarterly:
        L.append("\n【单季】")
        for r in quarterly:
            L.append(
                f"{r['start']} ~ {r['end']}：营收 {xbrl.fmt_money(r['revenue'])}"
                f"（同比 {xbrl.fmt_pct(r['yoy_revenue'])}，环比 {xbrl.fmt_pct(r['qoq_revenue'])}），"
                f"净利 {xbrl.fmt_money(r['net_income'])}"
                f"，净利率 {xbrl.fmt_pct(r['net_margin'])}"
            )
    env["text"] = "\n".join(L)

    cc = d.get("cross_check") or {}
    notes = [d.get("note") or ""]
    if cc.get("note"):
        notes.append("交叉验算：" + cc["note"])
    if d.get("missing"):
        notes.append(f"这家公司没有申报以下科目，相应位置是「—」："
                     f"{'、'.join(d['missing'])}。")
    notes.append("「—」表示**没有这个数**，不是 0。")
    env["note"] = " ".join(x for x in notes if x)
    return env


def get_analyst_view(ticker: str) -> dict:
    """
    取**第三方**（券商分析师）的评级分布、目标价区间、未来 EPS 一致预期。

    工具层在这里做三件事，都是为了不让「别人的观点」冒充「事实」：
      1. `data.third_party = True`，让上层拼接时无法忽略它的性质；
      2. 文本里每段都带来源与家数；
      3. 源站两个端点自己就对不上时，**把不一致原样说出来**（见 consistency）。
    """
    env = _envelope("get_analyst_view", {"ticker": ticker},
                    "Nasdaq 分析师汇总（第三方）")
    ticker = (ticker or "").upper().strip()
    if not ticker:
        env["text"] = "缺少股票代码。"
        return env

    d = analyst.get_analyst_view(ticker)
    if not d.get("ok"):
        env["text"] = f"{ticker} 的第三方分析师数据没取到：{d.get('error')}"
        env["note"] = "取不到就说取不到，不猜评级也不猜目标价。"
        return env

    tp = d.get("target_price") or {}
    rt = d.get("ratings") or {}
    eps = d.get("eps_forecast") or {}

    env["ok"] = True
    env["data"] = {
        "third_party": True,
        "target_price": tp,
        "ratings": {k: v for k, v in rt.items() if k != "brokers"},
        "broker_count": rt.get("broker_count"),
        "eps_forecast": eps,
        "consistency": d.get("consistency") or {},
        "missing": d.get("missing") or [],
    }

    L: list[str] = ["【第三方观点：券商分析师，由 Nasdaq 汇总 —— 不是本工具的结论】"]
    if tp:
        L.append(f"· 目标价：{analyst.fmt_target_range(tp)}")
        dist = "、".join(f"{k} {v}" for k, v in
                         (("买入", tp.get("buy")), ("持有", tp.get("hold")),
                          ("卖出", tp.get("sell"))) if v is not None)
        if dist:
            L.append(f"· 评级分布（源站汇总）：{dist}")
        if rt.get("mean"):
            L.append(f"· 评级均值：{rt['mean']}"
                     + (f"（{rt['summary']}）" if rt.get("summary") else ""))
        if tp.get("history"):
            L.append("· 近几期共识变化（买/持/卖）：")
            for h in tp["history"]:
                L.append(f"    {h['date']}  "
                         f"{h.get('buy')}/{h.get('hold')}/{h.get('sell')}"
                         f"  {h.get('consensus') or ''}")
    if eps.get("quarterly"):
        L.append("· 未来 EPS 一致预期（分析师家数 / 区间）：")
        for r in eps["quarterly"][:3]:
            L.append(f"    {r['period']}：{r.get('consensus_eps')}"
                     f"（{r.get('low')} ~ {r.get('high')}，{r.get('analysts')} 家）")
    env["text"] = "\n".join(L)

    notes = [d.get("note") or ""]
    if tp.get("as_of_note"):
        notes.append("时间锚：" + tp["as_of_note"])
    if tp.get("value_note"):
        notes.append(tp["value_note"])
    cons = d.get("consistency") or {}
    if cons.get("note"):
        notes.append("一致性检查：" + cons["note"])
    env["note"] = " ".join(x for x in notes if x)
    return env


# =====================================================================
# 六点五、工具注册表（给「模型挑工具」用）
# =====================================================================
# 这里用 OpenAI function-calling 的 schema 格式写，不是自创格式 ——
# 将来配上 Key，llm_client 直接把 TOOL_SPECS 塞进请求就能用，
# 不用为「模型调用」再写一层适配。

TOOL_SPECS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_quote",
            "description": "取一只美股的最新价格，含常规收盘价与盘前/盘后报价。问「现在多少钱」用这个。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string", "description": "美股代码，如 NVDA"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_price_range",
            "description": "取一只美股区间涨跌（起止价、涨跌幅、区间高低、日均量）。问「最近涨了多少」用这个。",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string"},
                    "period": {
                        "type": "string",
                        "enum": ["1m", "3m", "6m", "1y", "2y", "5y", "max"],
                        "description": "区间长度，默认 3m",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_next_earnings",
            "description": "取一只美股下一次财报的预告日期，以及最近几次实际发布日与 EPS。问「财报什么时候出」用这个。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_profile",
            "description": "取公司概况：全名、交易所、行业、市值、日均成交量、52 周区间。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_filing_changes",
            "description": "取最近两期年报「风险因素」的逐句差异：新增/删除/改写了什么。这是本项目的内核功能。",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ranking",
            "description": "取美股排行榜。问「今天哪些票成交最活跃」用这个。",
            "parameters": {
                "type": "object",
                "properties": {
                    "sort": {"type": "string", "enum": ["turnover", "volume", "mktcap", "chg"]},
                    "market": {"type": "string", "enum": ["", "NASDAQ", "NYSE", "AMEX"]},
                    "limit": {"type": "integer"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_symbols",
            "description": "按公司名或代码搜索美股标的。用户只说公司名（如「英伟达」）时，先用这个解析出代码。",
            "parameters": {
                "type": "object",
                "properties": {"keyword": {"type": "string"}},
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_status",
            "description": "取美股当前交易状态（盘前/交易中/盘后/休市）与距下次开盘还有多久。问「现在能交易吗」「美股开盘了吗」用这个。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_news",
            "description": ("取一只股票的公司事件与新闻，含 SEC 8-K/6-K 的法定事件条目"
                            "（业绩发布、高管变动、破产、退市通知…）与中外媒体标题。"
                            "问「最近有什么消息」「为什么跌了」「有没有大事件」用这个。"
                            "注意：只回原文标题，不含摘要与利好利空判断 —— "
                            "不要替用户下结论。"),
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_financials",
            "description": ("取一家公司在 SEC 申报的财务基本面：营收、净利润、毛利、"
                            "营业利润、研发费用，含年度与单季、同比与环比、利润率。"
                            "数据来自公司自己的 XBRL 原始申报（可核对），"
                            "是**事实**不是观点。问「这公司挣不挣钱」「业绩怎么样」"
                            "「营收有没有增长」用这个。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string", "description": "美股代码"},
                    "periods": {"type": "integer",
                                "description": "年度与季度各给几期，默认 4，最多 8"},
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_analyst_view",
            "description": ("取**第三方**券商分析师对这只票的看法：评级分布、目标价区间、"
                            "未来 EPS 一致预期（由 Nasdaq 汇总）。"
                            "这是**别人的观点**，不是本工具的结论 —— 复述时必须标明"
                            "「第三方观点」与分析师家数，绝不能当成事实或建议。"
                            "问「华尔街怎么看」「分析师怎么看」用这个。"),
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_kb",
            "description": "检索本地知识库：财报术语（10-K/20-F/前复权/盘前盘后）、本项目口径与已知限制、常见问题。问概念或「你们数据准不准」用这个。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
]

TOOL_SPECS.append({
    "type": "function",
    "function": {
        "name": "get_earnings_calendar",
        "description": "按日期范围查询多家公司或全市场的财报日历；问十月份有哪些公司出财报时使用，无需指定股票。单次最多62天。",
        "parameters": {"type": "object", "properties": {
            "start": {"type": "string", "description": "起始日期 YYYY-MM-DD"},
            "end": {"type": "string", "description": "结束日期 YYYY-MM-DD"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            "tickers": {"type": "array", "items": {"type": "string"}, "description": "可选的公司代码；空数组表示全市场"},
        }, "required": ["start", "end"]},
    },
})

# 名字 -> 实现。模型只能调到这张表里的东西，调不到的就当不存在。
TOOL_IMPL = {
    "get_quote": get_quote,
    "get_price_range": get_price_range,
    "get_next_earnings": get_next_earnings,
    "get_earnings_calendar": get_earnings_calendar,
    "get_profile": get_profile,
    "get_filing_changes": get_filing_changes,
    "get_ranking": get_ranking,
    "get_market_status": get_market_status,
    "search_symbols": search_symbols,
    "search_kb": search_kb,
    "get_news": get_news,
    "get_financials": get_financials,
    "get_analyst_view": get_analyst_view,
}


def call_tool(name: str, args: dict | None = None) -> dict:
    """按名字调工具。名字不认识、参数不认识都不抛异常，而是返回一个说明。"""
    args = args or {}
    fn = TOOL_IMPL.get(name)
    if fn is None:
        return {
            "ok": False,
            "tool": name,
            "args": args,
            "data": {},
            "text": f"没有名为 {name} 的工具。",
            "source": "",
            "as_of": _now_iso(),
            "note": f"可用工具：{', '.join(TOOL_IMPL)}",
        }
    import inspect

    sig = inspect.signature(fn)
    kwargs = {k: v for k, v in args.items() if k in sig.parameters}
    try:
        return fn(**kwargs)
    except Exception as exc:  # 工具层任何异常都降级成「这个工具查不到」，不打断问答
        traceback.print_exc()
        env = _envelope(name, args, "")
        env["text"] = f"调用 {name} 失败：{exc}"
        return env


def tool_names() -> list[str]:
    return list(TOOL_IMPL)


def warm_up(days: int = 8) -> None:
    """
    启动时预热：把 Nasdaq 的连接池建起来，并预取最近几天的财报日历。

    为什么需要它：扫日历是**几十个小请求**，冷启动时每条都要新建一次 TLS 连接
    （还要过代理），第一问会等十几秒。预热放在后台线程里，用户还在看首页的时候
    就已经把池子和最常用的那几天日历准备好了 —— 等他真的开口问，通常一两秒就答。
    """
    def job() -> None:
        today = date.today()
        targets = [
            today + timedelta(days=i)
            for i in range(1, days + 1)
            if (today + timedelta(days=i)).weekday() < 5
        ]
        try:
            # 顺手打一次个股接口，把到 api.nasdaq.com 的那条连接先建立出来
            _nasdaq_get("quote/NVDA/info?assetclass=stocks", ticker_for_referer="NVDA")
            with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
                list(pool.map(_calendar_day, targets))
        except Exception:
            pass

    threading.Thread(target=job, name="nasdaq-warmup", daemon=True).start()
