# -*- coding: utf-8 -*-
"""
新闻与「大事件」：三个来源，各管一段。

「对股价有影响的事」在事实上分成三类，混在一起会得出错误的时效判断：

  1. **公司自己依法披露的事件**（SEC 8-K / 6-K）—— **最权威**，
     而且带法定的 Item 编号（`2.02` 业绩发布、`5.02` 高管变动、`1.03` 破产、
     `3.01` 退市风险通知…）。缺点是外资公司（6-K）没有强制条目要求，
     而且 SEC 只记「已经提交」的事。
  2. **中文财经媒体的个股快讯**（新浪美股频道）—— 时效好、贴合国内关注点，
     但**是二手加工**，措辞里往往已经带了观点。
  3. **英文媒体的个股新闻**（Nasdaq）—— 时效标注细（"38 minutes ago"），
     覆盖面广，但同样是第三方观点。

项目的口径：**三条一起列出，各自标明来源和时间，不做合并解读**。
尤其不能做的一件事是「替用户判断这条是利空」——那是投资咨询，
而且二手新闻的标题本身就不可靠。

为什么中文那条从「东财全站搜索」换成了「新浪频道流」
--------------------------------------------------
原来用东财的 `search-api-web` 做关键词检索。它是**全站搜索**，不是个股检索，
所以搜「英伟达」回来的是 A 股回购、上海经济、CCUS、胖东来 —— 召回质量极差，
把无关新闻摆在页面上比不摆更糟（用户会以为这就是这只票的消息）。

换成新浪的美股频道流（`lid=2516`）之后有两个结构性好处：

  · **它本来就是美股频道**，50 条里没有一条 A 股，不用靠关键词碰运气；
  · **一条流服务所有标的**。拉一次（约 3 小时的时间窗）然后在**服务端**按
     标的中文名 / 代码过滤，请求量与关注几只票**完全无关** ——
     这正是本项目应对「请求量很高」的一贯做法（和行情推送同一思路）。

代价要说清楚：过滤是「宁缺毋滥」，单只票可能几个小时才命中一条。
这是事实，不是 bug —— 中文财经媒体本来就不会为每只美股都写稿。
所以英文的 Nasdaq 那一路不能去掉，它是命中量的主力。

一个必须说清楚的限制
--------------------
新闻是**外部内容**，本项目只做「按标的检索 + 按时间排序 + 标明出处」。
不摘要、不改写、不做情感判断。用户点链接去看原文。
这样做看起来「不够智能」，但任何对新闻的二次加工都会把
「第三方观点」混进这个工具的「事实」栏里，而两者必须泾渭分明。
"""

from __future__ import annotations

import html
import os
import re
import threading
import time

from core import edgar_client, http, quotes

# 8-K 的 Item 编号 → 中文。这是**法定条目**，所以可以放心做成固定映射；
# 它说的是「公司在哪件事上做了披露」，不是「这件事是好是坏」。
_ITEM_LABEL = {
    "1.01": "签订重大协议",
    "1.02": "终止重大协议",
    "1.03": "破产或接管",
    "2.01": "完成收购或资产处置",
    "2.02": "发布经营业绩（财报）",
    "2.03": "新增重大债务义务",
    "2.04": "债务加速到期",
    "2.05": "退出或处置活动相关成本（重组）",
    "2.06": "重大减值",
    "3.01": "退市或不符合持续上市标准通知",
    "3.02": "未注册的股权发行（潜在稀释）",
    "3.03": "证券持有人权利的重大变更",
    "4.01": "更换审计师",
    "4.02": "前期财务报表不再可依赖（重述）",
    "5.01": "控制权变更",
    "5.02": "董事或高管变动",
    "5.03": "章程或细则修改",
    "5.07": "股东大会表决结果",
    "6.01": "资产支持证券相关",
    "7.01": "依 FD 规则的披露",
    "8.01": "其他事项",
    "9.01": "财务报表与附件",
}

# 纯附件声明，几乎每份 8-K 都带，没有任何信息量。
# 不过滤掉的话，页面上每条事件都会显示「财务报表与附件」。
_ITEM_NOISE = {"9.01"}

_NEWS_TTL = int(os.environ.get("FILINGLENS_NEWS_TTL", "300"))

# 进程内 TTL 缓存。
#
# 为什么必须有：`nasdaq_news` 走海外代理，一次要 4~5 秒。页面每次自动刷新
# （盘中 1 分钟一次）都打一遍的话，既慢又平白给源站加压 —— 而新闻根本
# 不会一分钟好几条。SEC 那边已经有一层 30 分钟的落盘缓存，这里再兜一层，
# 保证「刷新页面」永远不会变成「重新抓一遍新闻」。
_mem_lock = threading.Lock()
_mem: dict[str, tuple[float, object]] = {}


def _memo(key: str, ttl: int, build):
    with _mem_lock:
        hit = _mem.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = build()
    with _mem_lock:
        _mem[key] = (time.time(), val)
    return val


def drop_cache() -> None:
    """清进程内缓存（测试与「强制刷新」用）。"""
    with _mem_lock:
        _mem.clear()

# ---------------------------------------------------------------------
# 新浪美股频道流（中文那一路的来源）
# ---------------------------------------------------------------------

# lid=2516 = 新浪财经「美股」频道。实测 50 条覆盖约 3 小时，最新一条是分钟级。
_WIRE_URL = ("https://feed.mix.sina.com.cn/api/roll/get"
             "?pageid=153&lid=2516&num=50&page=1")
# 一条流服务所有标的，所以刷新频率不必高 —— 30 秒一次，折算到每只票近似为零
_WIRE_TTL = int(os.environ.get("FILINGLENS_WIRE_TTL", "30"))

_wire_lock = threading.Lock()
_wire_state: dict = {"at": 0.0, "items": [], "error": ""}


def us_wire(force: bool = False) -> dict:
    """
    拉一次新浪美股频道流并缓存。**所有标的共用这一份**。

    返回 `{"items": [...], "at": 取到时刻, "cached": bool, "error": str}`。
    items 按时间倒序，每条含 `{docid, time, ts, title, intro, url, media}`。
    """
    with _wire_lock:
        if (not force and _wire_state["items"]
                and time.time() - _wire_state["at"] < _WIRE_TTL):
            return {"items": list(_wire_state["items"]), "at": _wire_state["at"],
                    "cached": True, "error": _wire_state["error"]}

    d = http.safe_json(_WIRE_URL, referer="https://finance.sina.com.cn/", timeout=15)
    rows = (((d or {}).get("result") or {}).get("data")) or []
    items: list[dict] = []
    for r in rows:
        try:
            ts = int(r.get("ctime") or 0)
        except (TypeError, ValueError):
            ts = 0
        title = _clean(r.get("title"))
        if not title:
            continue
        items.append({
            "docid": str(r.get("docid") or r.get("oid") or r.get("url") or title),
            "time": (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
                     if ts else ""),
            "ts": ts,
            "title": title,
            "intro": _clean(r.get("intro") or r.get("summary") or "")[:140],
            "url": r.get("url") or r.get("wapurl") or "",
            "media": _clean(r.get("media_name") or "") or "新浪财经",
        })
    items.sort(key=lambda x: x["ts"], reverse=True)

    err = "" if items else "新浪美股频道流没有返回可解析的条目"
    with _wire_lock:
        _wire_state.update({"at": time.time(), "items": items, "error": err})
    return {"items": items, "at": time.time(), "cached": False, "error": err}


# ---------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------

_LATIN = re.compile(r"[A-Za-z0-9]")


def _clean(s: str) -> str:
    """去 HTML 标签与实体，压掉多余空白。新闻标题里这两样都常见。"""
    t = re.sub(r"<[^>]+>", "", s or "")
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _rx_for(term: str) -> re.Pattern | None:
    """
    把一个检索词编译成匹配式。

    拉丁词（代码、英文名）必须加词边界，否则 `Meta` 会命中 `Metaverse`、
    `AMD` 会命中 `AMDOCS`。中文没有词边界的概念，直接子串匹配。
    """
    t = (term or "").strip()
    if len(t) < 2:
        # 单字符代码（F / T / C）做子串匹配等于全命中，直接放弃这一路，
        # 让它只靠中文名去找。
        return None
    if _LATIN.search(t):
        return re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])",
                          re.I)
    return re.compile(re.escape(t))


def _match_terms(ticker: str, names: list[str] | None) -> tuple[list[str], list]:
    """组装「这只票」的检索词 → 返回 `(词表, 匹配式表)`。"""
    terms: list[str] = []
    if len((ticker or "").strip()) >= 2:
        terms.append(ticker.strip().upper())
    for n in (names or []):
        n = (n or "").strip()
        if n and n.upper() not in [x.upper() for x in terms]:
            terms.append(n)
    rxs = [r for r in (_rx_for(t) for t in terms) if r]
    return terms, rxs


# =====================================================================
# 一、SEC 事件（8-K / 6-K）
# =====================================================================

def sec_events(ticker: str, limit: int = 10) -> dict:
    """公司在 SEC 提交的当期报告，带 Item 编号。"""
    ticker = (ticker or "").upper().strip()
    return _memo(f"sec:{ticker}:{limit}", _NEWS_TTL, lambda: _sec_events(ticker, limit))


def _sec_events(ticker: str, limit: int) -> dict:
    out = {"source": "sec-edgar", "kind": "事件", "ticker": ticker, "items": []}
    try:
        rows = edgar_client.recent_events(ticker, limit=limit)
    except Exception as exc:                          # noqa: BLE001
        out["error"] = f"SEC 事件取不到：{type(exc).__name__}"
        return out

    for r in rows:
        labels = [_ITEM_LABEL.get(i, f"Item {i}") for i in r["items"] if i not in _ITEM_NOISE]
        out["items"].append({
            "time": r["date"],
            "form": r["form"],
            "title": "、".join(labels) if labels else f"{r['form']} 提交",
            "items": [i for i in r["items"] if i not in _ITEM_NOISE],
            "detail": r.get("description") or "",
            "url": r.get("url") or "",
            "source": "SEC EDGAR",
        })
    out["ok"] = True
    out["as_of"] = time.time()
    return out


# =====================================================================
# 二、中文个股新闻（新浪美股频道流 + 服务端过滤）
# =====================================================================

# 新浪那条频道流一次只回 50 条、覆盖约 3 小时。单只票的命中本来就稀
# （几小时一条），而一条新闻滚出这个窗口之后就再也找不回来了 ——
# 用户上午看到的那条，下午刷新就没了，看起来像是「数据不可靠」。
# 所以命中的条目在这里留档：按标的存，超过 _SINA_KEEP_SEC 才丢。
_SINA_KEEP_SEC = int(os.environ.get("FILINGLENS_SINA_KEEP", str(6 * 3600)))
_sina_keep_lock = threading.Lock()
_sina_keep: dict[str, dict[str, dict]] = {}


def _sina_remember(ticker: str, hits: list[dict]) -> list[dict]:
    """
    把新命中的条目并入留档，返回留档里按时间倒序的全部条目。

    过期按**条目自己的发布时刻**算，不按「最后一次看到它的时刻」算 ——
    否则一条挂了很久的新闻会因为每轮都命中而被无限续命。

    **但在这一轮里还命中着的条目不参与过期判断。** 窗口（默认 6 小时）与
    频道流的实际覆盖时长并不一致：实测抓到过一条 8.5 小时前发布、此刻**仍然
    挂在流里**的稿子，它被窗口挡掉之后，页面就成了「中文频道流扫了 50 条，
    命中 2 条」却只列出 1 条 —— 用户的第一反应是「是不是漏抓了一条」。
    既然源站还列着它，它就不是「旧闻」，不该由窗口来否；窗口该管的是
    **已经掉出流之后还能留多久**。
    """
    now = time.time()
    live = {it.get("docid") or it.get("title") or "" for it in hits}
    with _sina_keep_lock:
        bucket = _sina_keep.setdefault(ticker, {})
        for it in hits:
            key = it.get("docid") or it.get("title") or ""
            if key:
                bucket[key] = it
        for key in [k for k, v in bucket.items()
                    if k not in live
                    and now - float(v.get("ts") or now) > _SINA_KEEP_SEC]:
            bucket.pop(key, None)
        kept = list(bucket.values())
    kept.sort(key=lambda x: str(x.get("ts") or x.get("time") or ""), reverse=True)
    return kept


def sina_news(ticker: str, names: list[str] | None = None, limit: int = 8,
              wire: dict | None = None) -> dict:
    """
    从**共用**的新浪美股频道流里，挑出属于这只票的条目。

    关键词是标的的**中文名**（"英伟达"）而不是代码 —— 这条流是中文媒体写的，
    标题里出现的是"英伟达"而非"NVDA"。中文名由 `quotes.cn_name()` 提供
    （数据来自腾讯报价的字段 [1]），拿不到时只剩代码那一路，命中会明显变少。

    命中结果会**留档**（见 `_sina_keep`）：频道流一次只覆盖约 3 小时，
    不留档的话上午看到的条目下午就没了。
    """
    ticker = (ticker or "").upper().strip()
    terms, rxs = _match_terms(ticker, names)
    out = {"source": "sina-us", "kind": "新闻", "ticker": ticker,
           "items": [], "terms": terms}

    if not rxs:
        out["ok"] = True
        out["error"] = "没有可用的检索词（代码太短且没有中文名）"
        out["as_of"] = time.time()
        return out

    w = wire or us_wire()
    if w.get("error") and not w.get("items"):
        out["error"] = w["error"]
        out["as_of"] = time.time()
        return out

    fresh = []
    seen: set[str] = set()
    for it in w.get("items") or []:
        blob = f"{it.get('title','')} {it.get('intro','')}"
        if any(r.search(blob) for r in rxs):
            # 同一条稿子在一轮频道流里出现两次是常事（编辑改标点重发也算一条）。
            # 这里按 docid 就地折一次：否则页面上会出现「命中 2 条 / 列出 1 条」
            # 这种自相矛盾的数字 —— 用户会先怀疑「是不是漏抓了一条」。
            key = it.get("docid") or it.get("title") or ""
            if key and key not in seen:
                seen.add(key)
                fresh.append(it)

    kept = _sina_remember(ticker, fresh)
    source = kept or fresh

    for it in source[:limit]:
        out["items"].append({
            "time": it.get("time") or "",
            "title": it.get("title") or "",
            "summary": it.get("intro") or "",
            "source": it.get("media") or "新浪财经",
            "url": it.get("url") or "",
            "docid": it.get("docid") or "",
        })
    out["ok"] = True
    out["as_of"] = time.time()
    out["scanned"] = len(w.get("items") or [])
    out["fresh_hits"] = len(fresh)
    out["kept"] = len(kept)
    return out


# =====================================================================
# 三、英文个股新闻（Nasdaq）
# =====================================================================

def nasdaq_news(ticker: str, limit: int = 6) -> dict:
    """
    Nasdaq 的个股新闻。

    两个字段坑，都是实测出来的：
      · **正文在 `title` 里**，`description` 反而是短的；
      · `url` 是相对路径（`/articles/...`），要自己补域名。

    这条路走海外代理（Nasdaq 在国内直连不通），一次 4~5 秒，
    所以外面套了一层 TTL 缓存。
    """
    ticker = (ticker or "").upper().strip()
    return _memo(f"nasdaq:{ticker}:{limit}", _NEWS_TTL,
                 lambda: _nasdaq_news(ticker, limit))


def _nasdaq_news(ticker: str, limit: int) -> dict:
    out = {"source": "nasdaq", "kind": "新闻", "ticker": ticker, "items": []}
    url = (f"https://api.nasdaq.com/api/news/topic/articlebysymbol"
           f"?q={ticker}|STOCKS&offset=0&limit={max(limit, 1)}&fallback=true")
    d = http.safe_json(
        url,
        headers={
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.nasdaq.com",
            "Referer": f"https://www.nasdaq.com/market-activity/stocks/{ticker.lower()}",
        },
        timeout=20,
        overseas=True,
        retries=1,
    )
    if d is None:
        out["error"] = "Nasdaq 新闻取不到（网络或代理问题）"
        return out

    rows = ((d or {}).get("data") or {}).get("rows") or []
    for it in rows[:limit]:
        link = it.get("url") or ""
        if link.startswith("/"):
            link = "https://www.nasdaq.com" + link
        out["items"].append({
            "time": it.get("created") or "",
            "ago": it.get("ago") or "",
            "title": _clean(it.get("title")),
            "source": it.get("publisher") or "Nasdaq",
            "url": link,
        })
    out["ok"] = True
    out["as_of"] = time.time()
    return out


# =====================================================================
# 四、合并成一份「事件与新闻」
# =====================================================================

def briefing(ticker: str, name: str = "", limit: int = 16,
             wire: dict | None = None) -> dict:
    """
    合并三源，按时间倒序，**每条都标明来自哪一源、哪一类**。

    刻意不做「去重成一条」：三家报道同一件事时口径、时间、措辞都不同，
    合并等于替用户选了一版。列在一起反而更有用 —— 也更能看出
    「公司什么时候自己披露的」与「媒体什么时候开始讨论的」之间的差距。

    **只给属于这只票的条目，不给「大盘快讯」。**
    曾经额外返回一份「不带过滤的最新美股快讯」，理由是「大盘、利率、同业的消息
    一样会让价格动」。这个理由本身没错，但实测把这条路推翻了一半：

        新浪那个所谓「美股频道」的 roll 接口，实际返回的是**全站滚动新闻**。
        抓一次 50 条里，除了欧洲央行、IMF，还混着
        「庞兴海同志逝世」「教师被安排合影后雷波县将迎新县长」「胡塞武装手搓导弹」。

    它不是「对股价有影响的消息」，它只是「站上此刻最新的新闻」。
    把它挂在某只票下面、和个股新闻用同一个「新闻」小标签并列，
    用户只会得出「这软件在乱抓新闻」这一个结论 —— 事实上确实是这样。
    所以这一路删掉了：**没有相关性过滤的新闻流，宁可不展示。**
"""
    ticker = (ticker or "").upper().strip()

    names: list[str] = []
    if (name or "").strip():
        names.append(name.strip())
    else:
        # 没给中文名就自己去要一个 —— 中文那条路全靠它
        cn = quotes.cn_name(ticker)
        if cn:
            names.append(cn)

    w = wire or us_wire()

    sec = sec_events(ticker, limit=8)
    sina = sina_news(ticker, names=names, limit=8, wire=w)
    ns = nasdaq_news(ticker, limit=6)

    items: list[dict] = []
    for src, kind in ((sec, "事件"), (sina, "新闻"), (ns, "新闻")):
        for it in src.get("items") or []:
            row = dict(it)
            row["kind"] = kind
            row["src"] = src.get("source")
            items.append(row)

    # SEC 给的是 YYYY-MM-DD，媒体给的是 YYYY-MM-DD HH:MM:SS，
    # 统一按字符串排序即可（前者等价于当天 00:00，排在同日后半段之后，
    # 这对「事件比新闻更早」的直觉不冲突，因为事件列表本来就带日期锚）。
    items.sort(key=lambda x: str(x.get("time") or ""), reverse=True)

    errors = [s.get("error") for s in (sec, sina, ns) if s.get("error")]

    return {
        "ok": any(s.get("ok") for s in (sec, sina, ns)),
        "ticker": ticker,
        "items": items[:limit],
        "counts": {"sec": len(sec.get("items") or []),
                   "sina": len(sina.get("items") or []),
                   "nasdaq": len(ns.get("items") or []),
                   # 扫了多少条、命中几条 —— 命中 0 时用户能分清
                   # 「真没有」和「扫都没扫到」
                   "scanned": len(w.get("items") or []),
                   "fresh_hits": sina.get("fresh_hits", 0)},
        # 让「用了哪些检索词」可见 —— 命中 0 条时，用户能立刻分清
        # 是「真的没有」还是「中文名没拿到，压根没搜对」
        "terms": sina.get("terms") or [],
        "names": names,
        "errors": errors,
        "as_of": time.time(),
        # 这句话必须跟结果一起走：它是这个功能的口径声明，不是免责套话。
        "note": ("以上为公司披露与第三方报道的原文标题，来自 SEC / 新浪财经（美股频道）"
                 "/ Nasdaq。这里不做摘要、不做解读、不判断利好利空 —— "
                 "请点开原文自行核对。中文媒体的个股命中量天然偏低（本栏只收"
                 "标题里确实提到这家公司的条目），英文那一路是主力。"),
    }
