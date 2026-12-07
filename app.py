"""
FilingLens 主入口 —— Flask 应用

把几件事拼成一个页面：
  1. 股票搜索（代码 / 中英文公司名 / 拼音）+ 美股排行榜（成交额、成交量、市值、涨跌幅）
  2. 行情 K 线图（新浪主源，自实现前复权）+ 数据新鲜度（时间戳 / 数据源 / 交易时段）
  3. 盘前 / 盘后报价 + **秒级实时推送**（服务端订阅 + SSE，见 core/stream.py）
  4. 当日分时走势（腾讯 usMinute）
  5. 事件与新闻（SEC 8-K/6-K 事件流 + 新浪美股频道 + Nasdaq）
  6. 财报发布日标注（标在 K 线上）
  7. 风险因素跨期差异（本项目的内核）
  8. 客服 agent：内置知识库 + 真数据工具，能答「这只怎么样 / 下次财报多久出」

行情相关的接口都带「这份数据是哪一刻的」，并且一律 no-store 禁掉浏览器缓存 ——
动态数据被浏览器缓存住的话，用户刷新看到的还是旧数字，而服务端日志一切正常，
这种「假死」极难排查。

启动：./.venv/Scripts/python.exe app.py          （端口被占时会直接说明，不会静默起不来）
       ./.venv/Scripts/python.exe app.py --port 5174
访问：http://127.0.0.1:5173
"""

from __future__ import annotations

import json
import os
import queue
import time
import traceback

from flask import (Flask, Response, jsonify, render_template, request,
                   stream_with_context)

from core import (agent, analyst, backtest, edgar_client, http, intraday, kb, kline,
                  llm_client, market_clock, model_config, news, quotes, stock_tools,
                  concepts, explainer, stream, symbol_index, symbols_catalog)

app = Flask(__name__)

@app.after_request
def _no_store_api(resp):
    """
    接口一律不许浏览器缓存；首页与静态资源也不许。

    这些是行情 / 榜单动态数据，一旦被浏览器按启发式规则缓存，
    用户刷新页面看到的还是旧数字 —— 表现就是「数据不更新」，
    而且这种假象在服务端日志里完全看不出来，非常难查。

    **首页 `/` 以前没被这条规则覆盖**，于是改了前端、重启了服务，
    浏览器却还拿缓存里的旧 HTML —— 用户看到的是「输入框还是老样子、
    搜索不到新功能」，而服务端返回明明已经是新的。这种「代码改了但页面没变」
    几乎都会被误判成「你根本没改」，所以首页也必须禁缓存。
    """
    path = request.path
    if path.startswith("/api/"):
        # 两个**静态内容**接口是例外：它们一天都不会变，允许浏览器缓存。
        # 别的接口照旧禁缓存 —— 行情数字被缓存住就是「页面不更新」，
        # 那种假象在服务端日志里完全看不出来。
        if path in ("/api/backtest/catalog", "/api/concepts"):
            resp.headers["Cache-Control"] = "private, max-age=3600"
            return resp
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    elif path == "/" or path.endswith(".html"):
        # HTML 绝不缓存；配合静态资源带版本号即可，这里简单起见也一律 no-cache，
        # 本地单用户场景下多一次条件请求的代价可以忽略。
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


# ---------- 一、健康检查 ----------


@app.get("/api/health")
def health():
    """报告各层依赖是否就绪，方便排查环境问题。"""
    status = {
        "edgar": False,
        "yfinance": False,
        "llm": llm_client.is_available(),
        "identity": edgar_client.EDGAR_IDENTITY,
        "proxy": quotes.PROXY,
        "feed": stream.feed.stats(),
    }
    try:
        import edgar  # noqa: F401

        status["edgar"] = True
    except Exception as exc:
        status["edgar_error"] = str(exc)
    try:
        import yfinance  # noqa: F401

        status["yfinance"] = True
    except Exception as exc:
        status["yfinance_error"] = str(exc)
    return jsonify(status)


@app.get("/api/sources")
def api_sources():
    """
    逐源自检：哪个数据源通、哪个不通、各花多久。**逐个真实发请求**。

    这个接口存在的唯一理由：本项目的数据源分布在「国内直连」和「海外代理」
    两侧（`core/http.py` 里写了为什么），出问题时第一个要回答的问题永远是
    「是网络还是解析」。有了它，一行 curl 就能分清，不用再去猜。
    """
    return jsonify(http.selfcheck())


# ---------- 一·五、历史回报回测（页面最上方）----------


def _bt_args() -> tuple:
    """回测接口共用的参数解析。任何非法输入都返回 (None, 错误信息)。"""
    g = request.get_json(silent=True) if request.is_json else None
    g = g if isinstance(g, dict) else {}

    def pick(k, default=""):
        v = g.get(k, request.args.get(k, default))
        return "" if v is None else str(v).strip()

    codes = g.get("codes") or request.args.get("codes") or ""
    if isinstance(codes, str):
        codes = [c for c in codes.replace("，", ",").split(",") if c.strip()]
    codes = [str(c).strip() for c in codes if str(c).strip()]

    try:
        amount = float(g.get("amount", request.args.get("amount", 0)) or 0)
    except (TypeError, ValueError):
        return None, "投入金额不是数字。"

    mode = pick("mode", "lump").lower()
    mode = "dca" if mode in ("dca", "monthly", "定投") else "lump"
    start = pick("start", "2015-01")
    end = pick("end") or time.strftime("%Y-%m-%d")
    return (codes, amount, mode, start, end), None


@app.post("/api/backtest")
def api_backtest():
    """
    单标的回测：一次性买入 / 每月定投，给收益曲线与年化。

    **口径写死在 core/backtest.py 里**：只算股价涨幅、不计分红。
    这一点必须由后端返回 `include_dividends: False`，让页面照着它标注 ——
    否则前端很容易写成「总回报」，那就变成了另一个（更好看的）数字。
    """
    args, err = _bt_args()
    if err:
        return jsonify({"ok": False, "error": err}), 400
    codes, amount, mode, start, end = args
    if not codes:
        return jsonify({"ok": False, "error": "请先选择一只标的（代码或名称）。"}), 400
    try:
        r = backtest.run_one(codes[0], amount, start, end, mode)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"回测失败：{exc}"}), 500
    return jsonify(_public(r))


@app.post("/api/backtest/compare")
def api_backtest_compare():
    """2~3 只标的对比。曲线归一到 100，与币种、价位无关，直接看谁涨得多。"""
    args, err = _bt_args()
    if err:
        return jsonify({"ok": False, "error": err}), 400
    codes, amount, mode, start, end = args
    if len(codes) < 2:
        return jsonify({"ok": False, "error": "至少选两只标的才能对比。"}), 400
    try:
        r = backtest.compare(codes, amount, start, end, mode)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"对比失败：{exc}"}), 500
    return jsonify(_public(r))


def _public(obj):
    """剥掉内部字段（下划线开头），避免把 `_dates` 这种大数组发给前端。"""
    if isinstance(obj, dict):
        return {k: _public(v) for k, v in obj.items() if not str(k).startswith("_")}
    if isinstance(obj, list):
        return [_public(v) for v in obj]
    return obj


def _has_cjk(text: str) -> bool:
    """文本里有没有汉字。用来区分「中文名检索」和「代码 / 英文检索」两种口径。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in text or "")


@app.get("/api/backtest/resolve")
def api_backtest_resolve():
    """
    选股下拉框的数据源：**空查询返回默认清单，有查询就模糊搜索**。

    `q` 为空时返回内置清单（纳指100 成分 → ETF/指数 → A 股），
    这样用户一点输入框就有东西可看，不必先知道要搜什么。

    有查询时：先在内置清单里模糊匹配（快、离线、可预期），
    本地结果太少再联网补充全市场检索（慢，但覆盖广）。
    两条来源合并时**按相关度排序**，不能让联网结果把精确命中挤下去。
    """
    kw = (request.args.get("q") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit") or 80), 200))
    except ValueError:
        limit = 80

    # 空查询：直接给默认清单（纳指100 为主，这是用户最常看的）。
    # **一律返回全量**，不按 limit 截断：清单只有 200 多条（12KB），
    # 而截断会让排在后面的「大宗商品 / 数字货币 / A 股」整组消失 ——
    # 用户看到的就是「怎么没有黄金、怎么没有四大行」。
    if not kw:
        allrows = symbols_catalog.catalog()
        return jsonify({"results": allrows, "total": len(allrows)})

    # 已经是代码形状就直接认，不去联网。
    #
    # ⚠ `str.isalpha()` 对**中文也返回 True**（'英伟达'.isalpha() is True），
    # 所以绝不能用它判断「像不像美股代码」—— 否则「英伟达」「茅台」都会被
    # 当成代码直接返回，下拉框里出现「英伟达=英伟达」这种没法选的结果。
    # 实测（2026-10-20）踩过一次。必须限制在 ASCII 字母。
    is_digit6 = kw.isdigit() and len(kw) == 6
    is_alpha = kw.isascii() and kw.isalpha() and len(kw) <= 6
    is_prefixed = kw[:2].lower() in ("sh", "sz", "bj") and kw[2:].isdigit() and kw.isascii()
    # 但**单字母 / 通用词**不该被当成代码：实测搜「q」会先返回一只叫 Q 的票，
    # 搜「etf」返回一只叫 ETF 的票，把它真正想要的 QQQ/TQQQ 挤到后面。
    # 单字符一律按关键词处理；常见英文缩写也排除。
    if len(kw) == 1:
        is_alpha = False
    if kw.isascii() and kw.isalpha() and kw.lower() in _NOT_SYMBOL_WORDS:
        is_alpha = False
    if is_digit6 or is_alpha or is_prefixed:
        code, market = backtest.normalize_code(kw)
        if market == "ambiguous":
            return jsonify({"results": [],
                            "error": f"{kw} 有歧义：既是上证综指（sh{kw}）也是深市个股（sz{kw}），请写明前缀。"})
        # 即使输的是代码，也要带上：
        #   1. 内置清单里同代码的中文名（下拉框更易读）；
        #   2. 名称命中该词的标的 —— 实测「apple」会直认成一只真叫 APPLE 的票，
        #      但用户想要的显然是苹果 AAPL。只返回 APPLE 会让人以为搜不到苹果。
        named = [r for r in symbols_catalog.catalog() if r["code"].lower() == code.lower()]
        base = [{"code": code, "name": named[0]["name"] if named else kw.upper(),
                 "market": market, "group": "代码"}]
        also = [r for r in symbols_catalog.search(kw, limit=limit)
                if r["code"].lower() != code.lower()]
        # 英文名也要能搜到：内置清单里存的是中文名（「苹果」），搜 `apple` 匹配不上；
        # 而 `APPLE` 恰好是一只真实代码，于是只返回它，用户会以为搜不到苹果。
        # 这时候补一次联网检索（实测 web 搜索能正确给出 AAPL=Apple）。
        # 只在「本地结果很少」时补，避免每次输入代码都多一次网络往返。
        if len(also) < 5:
            try:
                for h in quotes.search_stocks(kw, limit=6) or []:
                    c = h.get("ticker") or ""
                    if not c:
                        continue
                    norm, mkt = backtest.normalize_code(c)
                    if mkt == "ambiguous" or norm.lower() == code.lower():
                        continue
                    if any(x["code"].lower() == norm.lower() for x in base + also):
                        continue
                    also.append({"code": norm, "name": h.get("name") or c,
                                 "market": mkt, "group": "搜索"})
            except Exception:
                pass
        return jsonify({"results": (base + also)[:limit]})

    out: list[dict] = []
    seen: set[str] = set()

    def take(rows):
        for r in rows:
            key = r["code"].upper()
            if key not in seen:
                seen.add(key)
                out.append(r)

    # 1) 内置清单模糊搜索（「美」→ 美光；「q」→ QQQ / TQQQ / SQQQ）
    #    这一层带中文名和分组，是「好读」的那部分。
    take(symbols_catalog.search(kw, limit=limit))

    # 1.5) 全市场索引（6956 只，本地、~30ms）。
    #      内置清单只有 150 只，输入 `m` 只能碰到几只；用户要的是「打个 m 就有 MU」
    #      乃至一整批 M 开头的公司。索引只给英文名，所以排在中文清单之后补充。
    try:
        for row in symbol_index.search(kw, limit=limit):
            code = row["ticker"]
            if backtest.normalize_code(code)[1] != "us":
                continue                      # 索引只覆盖美股
            take([{"code": code, "name": row.get("name") or code,
                   "market": "us", "group": "美股"}])
            if len(out) >= limit:
                break
    except Exception:                                    # noqa: BLE001
        pass

    # 2) 本地命中太少时，联网补全市场（覆盖中文名、A 股、拼音）
    if len(out) < 12:
        try:
            hits = quotes.search_stocks(kw, limit=10)
        except Exception:
            hits = []
        web = []
        for h in hits or []:
            # 字段名是 `ticker`（quotes.search_stocks 的返回形状），不是 `symbol`/`code`。
            # 写成那两个会取不到值，于是下拉框的代码列全都退化成公司名 ——
            # 「英伟达 英伟达」看着像有结果，其实一行都选不了。
            code = h.get("ticker") or h.get("symbol") or h.get("code") or ""
            if not code:
                continue
            # 中文查询要求名称里真的含这个词。源站的模糊匹配在「没找到」时会
            # 回一串「猜你想搜」（实测搜「闪迪」返回 纳斯达克 / SK海力士 /
            # 英伟达 / 美光 / 特斯拉），排在真正的 SNDK 前面 —— 对下拉框来说
            # 这就是纯噪声：用户点第一个会回测成另一家公司。
            name = str(h.get("name") or "")
            if _has_cjk(kw) and kw not in name:
                continue
            norm, market = backtest.normalize_code(code)
            if market == "ambiguous" or norm.upper() in seen:
                continue
            web.append({"code": norm, "name": name or code,
                        "market": market, "group": "搜索"})
        take(web)

        # 3) A 股名称（新浪 A 股 suggest）+ 中文指数别名
        take([{k: v for k, v in h.items() if k != "kind"}
              for h in _cn_suggest(kw, limit=6)])

    return jsonify({"results": out[:limit]})


@app.get("/api/concepts")
def api_concepts():
    """
    炒股概念百科：整包下发，前端本地过滤。

    内容里同时给了 A 股与美股两套口径 —— 同一个词两边规则常常相反
    （最典型是「涨跌停」：A 股有，美股没有）。混成一段会把新手教错。
    """
    resp = jsonify({
        "groups": concepts.grouped(),
        "stats": concepts.stats(),
    })
    # 内容基本不变，允许浏览器缓存一小时；省得每次刷新都重新传 40KB
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.post("/api/concept/explain")
def api_concept_explain():
    """
    用大白话把这个概念重讲一遍（大模型）。

    静态文案是「事实层」，必须准确但天生像教科书；这里负责把它翻译成生活语言。
    两者分工不同，所以不合并。
    """
    body = request.get_json(silent=True) or {}
    cid = str(body.get("id") or "").strip()
    follow = str(body.get("follow_up") or "").strip()
    if not cid:
        return jsonify({"ok": False, "error": "缺少 id"}), 400
    try:
        return jsonify(explainer.explain_concept(cid, follow_up=follow))
    except Exception as exc:                                  # noqa: BLE001
        return jsonify({"ok": False, "error": f"讲解失败：{exc}"}), 500


@app.post("/api/concept/ask")
def api_concept_ask():
    """自由提问炒股概念（同样走大白话提示词，本地概念库作参考材料）。"""
    body = request.get_json(silent=True) or {}
    q = str(body.get("question") or body.get("q") or "").strip()
    if not q:
        return jsonify({"ok": False, "error": "问题不能为空"}), 400
    try:
        return jsonify(explainer.explain_question(q))
    except Exception as exc:                                  # noqa: BLE001
        return jsonify({"ok": False, "error": f"讲解失败：{exc}"}), 500


@app.get("/api/backtest/catalog")
def api_backtest_catalog():
    """
    回测选股的**完整清单，一次性下发**，前端在本地做过滤。

    为什么要有这个接口（而不是每次输入都打 resolve）：
    用户原话「这个不需要每次输入都发请求吧，直接前端部分做过滤呀，
    只用一开始加载页面的时候请求整个列表，不然贼慢，打字半天都没看到列表出来」。
    实测敲 `m` 要等一次往返 + 200ms 防抖，慢的时候肉眼可见；而清单只有
    ~225 条（约 20KB），一次拿完、本地过滤是零延迟。

    返回用**数组**而不是对象数组，省掉一半体积：
        [["NVDA", "英伟达", "us", "纳指100"], ...]
    """
    rows = [[r["code"], r["name"], r["market"], r["group"]] for r in symbols_catalog.catalog()]
    resp = jsonify({"rows": rows, "count": len(rows),
                    "columns": ["code", "name", "market", "group"]})
    # 清单一天内基本不变；允许浏览器缓存，第二次打开就是 0 请求
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


# 这些是「搜索关键词」而不是股票代码，输入它们时应该去清单里模糊搜，
# 而不是直接当成一只票。实测踩过：搜「etf」优先返回了一只代码就叫 ETF 的票。
_NOT_SYMBOL_WORDS = {
    "etf", "index", "fund", "adr", "stock",     # 通用英文词
}


def _cn_suggest(kw: str, limit: int = 6) -> list[dict]:
    """
    A 股名称 → 代码，用新浪 suggest（`type=11` 是 A 股）。

    返回格式：`var suggestvalue="名称,11,600519,sh600519,...";`
    只取**股票**（type 11），跳过基金/债券/港美股，否则「茅台」会带出一堆基金。
    """
    out: list[dict] = []

    # 先查指数别名表。新浪 suggest 不返回指数（「沪深300」只会给 ETF），
    # 而回测里指数恰恰是「定投到底赚多少」最典型的对象，必须能直接搜到。
    # 命中一条就停：`沪深` 同时是 `沪深300` 的前缀，不 break 会塞两条一样的进来。
    low = kw.lower().replace(" ", "")
    for alias, code, label in _CN_INDEX_ALIAS:
        if alias in low:
            out.append({"code": code, "name": label, "market": "cn",
                        "group": "指数"})
            break

    try:
        r = http.get("https://suggest3.sinajs.cn/suggest/type=11,12&key=" + kw,
                     headers={"Referer": "https://finance.sina.com.cn/"}, timeout=15, retries=0)
        r.encoding = "gbk"
        body = r.text
        payload = body.split('"')[1] if '"' in body else ""
    except Exception:
        return out

    for item in payload.split(";"):
        parts = item.split(",")
        if len(parts) < 5 or parts[1] != "11":
            continue
        name, raw, sym = parts[0], parts[2], parts[3]
        if not sym or not sym[:2].lower() in ("sh", "sz", "bj"):
            continue
        code, market = backtest.normalize_code(sym)
        if market != "cn" or any(x["code"] == code for x in out):
            continue
        out.append({"code": code, "name": name, "market": "cn", "group": "A 股"})
        if len(out) >= limit:
            break
    return out


# 中文指数名 → 代码。只收回测里真正会用的那几个，避免猜错。
_CN_INDEX_ALIAS = (
    ("沪深300", "sh000300", "沪深300指数"),
    ("沪深", "sh000300", "沪深300指数"),
    ("上证50", "sh000016", "上证50指数"),
    ("中证500", "sh000905", "中证500指数"),
    ("中证1000", "sh000852", "中证1000指数"),
    ("科创50", "sh000688", "科创50指数"),
    ("上证指数", "sh000001", "上证综指"),
    ("上证综指", "sh000001", "上证综指"),
    ("深证成指", "sz399001", "深证成指"),
    ("创业板指", "sz399006", "创业板指"),
    ("纳指100", "QQQ", "纳斯达克100 ETF"),
    ("纳斯达克100", "QQQ", "纳斯达克100 ETF"),
    ("纳指", "QQQ", "纳斯达克100 ETF"),
    ("标普500", "SPY", "标普500 ETF"),
    ("标普", "SPY", "标普500 ETF"),
)


# ---------- 二、行情 ----------

_TICKER_MAX = stream.MAX_TICKERS


def _tickers_arg() -> list[str]:
    """
    解析标的参数。支持 `?tickers=NVDA,AAPL` 与 `?ticker=NVDA` 两种写法。

    去重且保序 —— 顺序对用户是有意义的（第一个是主标的），
    不能因为用了 set 就变成随机的。
    """
    raw = (request.args.get("tickers") or request.args.get("ticker") or "")
    out: list[str] = []
    for part in raw.replace(";", ",").split(","):
        t = part.strip().upper()
        if t and t not in out:
            out.append(t)
    return out[:_TICKER_MAX]


@app.get("/api/price")
def api_price():
    """
    只返回 K 线本身。

    刻意**不含**财报提交日 —— 那个要访问 SEC，比行情慢一个数量级。
    挤在一起会让用户点开股票后干等十几秒才看到图。
    提交日改由 /api/earnings 单独拉，回来了再补到图上。

    周期（`tf`）支持 日/周/月/季/年/5分/15分/30分/60分，以及自定义
    `c<N>d`（N 日）/ `c<N>m`（N 分）。周线及以上是**本地按日线聚合**的，
    不额外发请求；分钟线走新浪，最多 1023 根。
    """
    ticker = (request.args.get("ticker") or "").strip().upper()
    period = request.args.get("period") or "2y"
    tf = request.args.get("tf") or "d"
    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400

    try:
        # 传一个字典进去接收「本次是联网取的还是读的缓存」。
        # 必须在 get_splits() 之前拿到 —— 它内部会再读一次行情、正好命中刚写好的
        # 缓存，晚一步看就会把「刚联网取过」误报成「来自本地缓存」。
        prov: dict = {}
        got = kline.get_kline(ticker, tf=tf, period=period, provenance=prov)
        spec, df = got["spec"], got["df"]
        # 拆股 / 财报日只对日线及更长的周期有意义；分钟线的横轴是时刻不是日期，
        # 硬标上去只会落到不相干的位置。
        splits = [] if spec["intraday"] else quotes.get_splits(ticker)
        # 只保留落在当前视图内的拆股事件，避免图上标注跑到视野外
        if splits and not df.empty:
            lo, hi = df["date"].iloc[0], df["date"].iloc[-1]
            splits = [s for s in splits if lo <= s["date"] <= hi]

        # 数据时间戳：前端要把它显示出来，用户才知道图里最后一根是哪天的，
        # 也才分得清「数据没更新」和「市场本来就没开」。
        mkt = market_clock.market_state()
        fresh = quotes.price_freshness(ticker)
        fresh["from_cache"] = bool(prov.get("from_cache"))
        if spec["intraday"]:
            # 分钟线走的是另一个源，日线的「新鲜度」说法会误导人，直接换掉
            fresh = {"source": got["source"], "from_cache": False,
                     "bars": int(len(df)), "intraday": True}
        return jsonify(
            {
                "ticker": ticker,
                "period": period,
                "tf": spec["key"],
                "tf_label": spec["label"],
                "intraday": bool(spec["intraday"]),
                "adjusted": bool(got["adjusted"]),
                "note": got.get("note") or "",
                "warn": got.get("warn") or "",
                "dates": df["date"].tolist(),
                "ohlc": quotes.to_echarts_ohlc(df),
                "volume": df["volume"].tolist(),
                "splits": splits,
                "data_time": df["date"].iloc[-1] if not df.empty else None,
                "bar_count": int(len(df)),
                "fetched_at": time.time(),
                "freshness": fresh,
                "market": mkt,
                "next_open": market_clock.next_open_hint(),
            }
        )
    except Exception as exc:
        return jsonify({"error": f"行情获取失败：{exc}"}), 500


@app.get("/api/quote")
def api_quote():
    """
    常规收盘价 + 盘前 / 盘后报价。

    为什么单独一个接口、不并进 `/api/price`：美股的盘前盘后是**高频变动**的，
    刷新节奏该比日 K 快得多；而且日 K 只是画图需要，盘前盘后只是顶部一行数字。
    并在一起的话，只想更新那行数字也得把整条 K 线重画一遍。

    身份校验：新浪这个报价接口的符号映射偶有错配，所以这里拿日 K 最后一根的
    收盘价当**独立锚点**（`anchor_close`）去比。锚不上就 `verified=False`，
    前端据此不展示 —— 宁可少一个数字，也不能把来路可疑的价摆给用户。

    「当前该显示哪一段」（盘前 / 常规 / 盘后）由 `quotes.pick_showing()` 决定。
    这段逻辑以前在这里内联写了一遍，实时推送的每个 tick 又写了一遍，
    结果盘前时页面说「盘前」、客服说「收盘」—— 同一份数据两套口径。
    现在只有一份实现，三个调用方共用。
    """
    ticker = (request.args.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400

    try:
        # 拿日 K 的最后收盘价当锚点。命中缓存时这一步是纯本地读，很快。
        df = quotes.get_price_history(ticker, period="1y")
        anchor = float(df["close"].iloc[-1]) if not df.empty else None

        q = quotes.get_extended_quote(ticker, anchor_close=anchor)
        if q.get("error"):
            return jsonify({"ticker": ticker, **q, "market": market_clock.market_state()}), 502

        mkt = market_clock.market_state()
        return jsonify(
            {
                "ticker": ticker,
                **q,
                "showing": quotes.pick_showing(q),
                "market": mkt,
                "next_open": market_clock.next_open_hint(),
                "server_time": time.time(),
            }
        )
    except Exception as exc:
        return jsonify({"error": f"报价获取失败：{exc}"}), 500


@app.get("/api/stats")
def api_stats():
    """
    行情面板里**新浪给不了**的那几格：股息率 / 年化分红 / 市净率 / 换手率
    / 板块 / 行业 / 3 个月均量。

    为什么不并进 `/api/quote`：那个接口是报价行的快路径（实时推送的每个 tick
    都要用它），而这里要访问 Nasdaq，走代理 2~5 秒。挤在一起等于让
    「价格什么时候刷新」被一个慢接口拖着 —— 上一版就是因为这类耦合被投诉过。

    取不到时如实返回 `ok=false` 与原因，不填 0：股息率 0% 和「不知道」
    是两件事，混起来会让一只高股息股看起来像不分红。
    """
    ticker = (request.args.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400
    try:
        return jsonify({"ticker": ticker,
                        **analyst.get_valuation_profile(ticker)})
    except Exception as exc:
        return jsonify({"ticker": ticker, "ok": False,
                        "error": f"估值补充信息取不到：{exc}"}), 502


@app.get("/api/ticks")
def api_ticks():
    """
    一次性取一批标的的当前 tick。**首屏**与**轮询降级**两个用途。

    为什么需要它，而不是让前端退回去调 `/api/quote`：
    `/api/quote` 是「一只票一整块报价」（含盘前盘后、锚点校验、日 K 缓存读取），
    每次都要走一遍那套流程，而且**不走批量**。看三只票就是三个请求、三次校验。
    这里走的是和实时推送**完全相同**的取数与组装代码（`stream.fetch_round`
    + `stream.make_tick`），一次批量搞定一批标的，口径也不会和推送那边分叉。

    顺带把标的登记进服务端订阅表，所以即使 SSE 因为浏览器/代理的原因连不上，
    用户看到的数据依然是「服务端在替我取」而不是「每开一个页面多打一份源站」。
    """
    tickers = _tickers_arg()
    if not tickers:
        return jsonify({"error": "缺少 tickers 参数"}), 400
    try:
        return jsonify(stream.feed.poll(tickers))
    except Exception as exc:
        return jsonify({"error": f"取 tick 失败：{exc}"}), 500


@app.get("/api/stream")
def api_stream():
    """
    实时行情推送（SSE）。

    为什么是 SSE 而不是 WebSocket：这条流是**单向**的（服务端 → 页面），
    SSE 用普通 HTTP 就够，浏览器原生 `EventSource` 自带断线重连，
    不需要额外协议库、不需要给 werkzeug 挂异步框架。

    连接生命周期：先推一帧 `hello`（含推送间隔）+ 每只票的历史 tick 回填，
    之后每有一个新 tick 就推一帧；另外每 15 秒发一个注释帧当心跳 ——
    中间层（代理、网关）看到长时间无数据会掐连接，心跳是防这个的。
    """
    tickers = _tickers_arg()
    if not tickers:
        return jsonify({"error": "缺少 tickers 参数"}), 400

    def _gen():
        sub = stream.feed.subscribe(tickers)
        try:
            yield _sse({"type": "hello", "tickers": tickers,
                        # 报当前生效的间隔：收盘后服务端会自动降频到 3 秒，
                        # 页面上还写「0.5 秒一推」就成假话了
                        "interval_ms": stream.feed._pace_ms(),
                        "note": ("源站快照不是逐笔成交，价格动了才更新；"
                                 "服务端每轮只打 1 个批量请求，与盯几只无关"),
                        "server_time": time.time()})
            # 回填：新连上来的页面立刻有一条连续的线，而不是从空白等第一个 tick
            for t in tickers:
                yield _sse({"type": "snapshot", **stream.feed.snapshot(t)})
            heartbeat = time.time()
            while True:
                try:
                    ev = sub.q.get(timeout=1.0)
                except queue.Empty:
                    ev = None
                if ev is not None:
                    yield _sse(ev)
                if time.time() - heartbeat >= 15:
                    heartbeat = time.time()
                    yield ": hb\n\n"          # SSE 注释帧，只作保活，客户端会忽略
        finally:
            stream.feed.unsubscribe(sub)

    resp = Response(stream_with_context(_gen()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache, no-transform"
    resp.headers["Connection"] = "keep-alive"
    # 告诉可能存在的反向代理「别缓冲」—— 否则 SSE 会被攒成一坨一起发，
    # 表现就是「页面每隔几十秒猛地跳一次」而不是平滑地在动。
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


def _sse(payload: dict) -> str:
    """把一个事件编码成 SSE 帧。只发 data 行，事件类型放 payload 里。"""
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


@app.get("/api/intraday")
def api_intraday():
    """
    当日 1 分钟分时（腾讯 usMinute）。

    为什么它和 `/api/ticks` 是两个接口而不是一个：分时的粒度是**分钟**、
    缓存以分钟计；tick 的粒度是**秒**。挤在一起的话，要么每秒重拉一遍分时
    （浪费且会被源站限流），要么让每秒的 tick 被分钟级的缓存拖住。
    """
    ticker = (request.args.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400
    try:
        return jsonify(intraday.get_intraday(ticker))
    except Exception as exc:
        return jsonify({"ok": False, "ticker": ticker,
                        "error": f"分时获取失败：{exc}"}), 500


@app.get("/api/news")
def api_news():
    """
    事件与新闻：SEC 8-K/6-K 事件流 + 新浪美股频道（中文）+ Nasdaq（英文）。

    另外单独返回一份**不带过滤**的最新美股快讯（`wire`）——
    「对股价有影响的新闻」并不总是关于你这只票的：大盘、利率、同业的消息
    一样会让价格动，而按标的过滤恰好会把它们全滤掉。

    三个来源的可用性差别很大（SEC 与 Nasdaq 是慢接口，各有缓存），
    所以这里**不因为一个源失败就整体报错**，而是把失败原因放进 `errors`
    让页面如实标出来。
    """
    ticker = (request.args.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400
    name = (request.args.get("name") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit") or 16), 40))
    except ValueError:
        limit = 16
    try:
        return jsonify(news.briefing(ticker, name=name, limit=limit))
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"ok": False, "ticker": ticker,
                        "error": f"新闻获取失败：{exc}"}), 500


@app.get("/api/earnings")
def api_earnings():
    """定期报告提交日，单独一个慢接口，前端拿到后再补到 K 线上。"""
    ticker = (request.args.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400
    try:
        return jsonify({"ticker": ticker, "earnings": quotes.get_earnings_dates(ticker)})
    except Exception as exc:
        return jsonify({"ticker": ticker, "earnings": [], "error": str(exc)})


@app.get("/api/earnings/next")
def api_next_earnings():
    """Published future earnings calendar, distinct from historical SEC filing dates."""
    import re

    ticker = (request.args.get("ticker") or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9._^-]{0,19}", ticker):
        return jsonify({"error": "请提供有效的 ticker 参数"}), 400
    try:
        return jsonify(stock_tools.get_next_earnings(ticker))
    except Exception:
        app.logger.exception("Next earnings lookup failed for %s", ticker)
        return jsonify({"ok": False, "text": "下次财报日期查询失败，请稍后重试。",
                        "data": {"next": None}}), 502


# ---------- 三、披露差异（内核）----------


@app.get("/api/diff")
def api_diff():
    ticker = (request.args.get("ticker") or "").strip().upper()
    section = request.args.get("section") or "risk_factors"
    # form 留空 = 自动（先 10-K 再 20-F）；显式指定则只用那一种
    form = (request.args.get("form") or "").strip().upper() or None
    use_llm = request.args.get("llm", "1") != "0"

    if not ticker:
        return jsonify({"error": "缺少 ticker 参数"}), 400

    try:
        # 分析逻辑与缓存都放在 stock_tools 里，客服 agent 的「披露变了什么」
        # 走的是**同一个函数、同一份缓存** —— 否则页面上刚算完，agent 那边
        # 又问一遍 SEC，用户会觉得这俩不是一个系统。
        return jsonify(
            stock_tools.analyze_filing(ticker, section=section, form=form, use_llm=use_llm)
        )
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"分析失败：{exc}", "reason": "internal"}), 500


@app.post("/api/diff/translate")
def api_diff_translate():
    from core import diff_reader
    if not request.is_json or (request.content_length or 0) > 100000:
        return jsonify({"error": "请提交有效的原文。"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("texts"), list):
        return jsonify({"error": "请提交待翻译原文列表。"}), 400
    try:
        return jsonify({"readings": diff_reader.translate(payload["texts"])})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError:
        return jsonify({"error": "译文暂时无法保存，请稍后重试。"}), 500


# ---------- 四、搜索与排行 ----------

# 排行结果缓存：(sort|market|kind|limit) -> (时间戳, 行数据)
_RANK_CACHE: dict[str, tuple[float, list]] = {}


def _rank_ttl() -> int:
    """
    榜单缓存时长也跟着交易时段走。

    原来固定 10 分钟，盘中刷新一次要等很久；收盘后数据本就不变，
    缓存久一点可以少打源站。
    """
    state = market_clock.market_state().get("state")
    return 60 if state in ("pre", "open", "post") else 600


# 每个排序维度对应的字段，用来判断源站到底有没有给这一列
_RANK_FIELD = {"turnover": "turnover", "volume": "volume", "mktcap": "mktcap", "chg": "change_pct"}


@app.get("/api/search")
def api_search():
    """
    按代码或公司名搜索美股，返回带交易所信息的候选列表。

    两条来源合并，顺序有讲究：
      1. **本地全市场索引**（`symbol_index`）先上 —— 它能在 30ms 内给出
         「以 s 开头的 541 家公司里市值最大的那批」，这是联网源做不到的
         （实测联网搜索输入 `s` 只回 `S, SKHY, SPCX...`，SNDK 根本不在）。
      2. **联网检索**兜底 —— 主要是为了中文名（「英伟达」「星巴克」）
         和拼写变体，本地索引只有英文名。
    同一只票只留一条，索引那条优先（它带市值，可用于排序说明）。
    """
    kw = (request.args.get("q") or "").strip()
    if not kw:
        return jsonify({"results": []})
    try:
        limit = max(1, min(int(request.args.get("limit") or 10), 30))
    except ValueError:
        limit = 10

    out: list[dict] = []
    seen: set[str] = set()

    # ① 本地索引：快、覆盖面广，按「匹配优先级 → 市值倒序」排好
    try:
        for row in symbol_index.search(kw, limit=limit):
            t = row["ticker"]
            if t in seen:
                continue
            seen.add(t)
            out.append({"ticker": t, "name": row["name"],
                        "market_cap": row.get("market_cap"),
                        "sector": row.get("sector") or "",
                        "exchange": "", "type": "股票", "source": "index"})
    except Exception:                                        # noqa: BLE001
        pass                                  # 索引没建好就只靠联网，不影响搜索

    # ② 联网兜底：中文名、拼音、以及索引里没有的标的
    if len(out) < limit:
        try:
            for row in quotes.search_stocks(kw, limit=limit) or []:
                t = (row.get("ticker") or "").upper()
                if not t or t in seen:
                    continue
                seen.add(t)
                out.append(row)
                if len(out) >= limit:
                    break
        except Exception:                                    # noqa: BLE001
            if not out:
                return jsonify({"error": "搜索失败：两个来源都不可用", "results": []}), 500

    return jsonify({"query": kw, "results": out[:limit],
                    "index": symbol_index.stats()})


@app.get("/api/top")
def api_top():
    """美股排行榜。sort=turnover|volume|mktcap|chg，market=空|NASDAQ|NYSE|AMEX，kind=stock|all。"""
    sort = request.args.get("sort") or "turnover"
    market = (request.args.get("market") or "").strip().upper()
    kind = (request.args.get("kind") or "stock").strip().lower()
    try:
        limit = max(1, min(int(request.args.get("limit") or 20), 50))
    except ValueError:
        limit = 20

    key = f"{sort}|{market}|{kind}|{limit}"
    ttl = _rank_ttl()
    hit = _RANK_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        rows, fetched_at = hit[1], hit[0]
        from_cache = True
    else:
        try:
            rows = quotes.get_stock_ranking(sort=sort, market=market, limit=limit, kind=kind)
        except Exception as exc:
            # 取不到新的就退回上一次的，但把缓存年龄如实报出去
            if not hit:
                return jsonify({"error": f"排行榜获取失败：{exc}", "rows": []}), 500
            rows, fetched_at = hit[1], hit[0]
            from_cache = True
        else:
            fetched_at = time.time()
            _RANK_CACHE[key] = (fetched_at, rows)
            from_cache = False

    # 非交易时段源站常把成交量/涨跌幅整列返回 0，这时榜单只是源站原始顺序，
    # 明确告诉前端，免得用户把字母序误当成成交量排名。
    field = _RANK_FIELD.get(sort, "volume")
    available = any((r.get(field) or 0) > 0 for r in rows)
    return jsonify(
        {
            "sort": sort,
            "market": market,
            "kind": kind,
            "rows": rows,
            "cached": from_cache,
            "cache_age": round(time.time() - fetched_at, 1),
            "fetched_at": fetched_at,
            "ttl": ttl,
            "metric_available": available,
            "metric_label": quotes.RANK_SORTS.get(sort, sort),
            "market_state": market_clock.market_state(),
        }
    )


# ---------- 五、客服 agent ----------


@app.get("/api/model")
def api_model_status():
    knowledge = kb.stats()
    return jsonify({**model_config.public_status(), "knowledge": {
        "docs": knowledge["docs"], "chunks": knowledge["chunks"],
        "storage": "Markdown 文件", "search": "BM25", "database": None}})


@app.post("/api/model")
def api_model_configure():
    from urllib.parse import urlsplit
    local_hosts = ("localhost", "127.0.0.1", "::1")
    origin = request.headers.get("Origin")
    if (request.remote_addr not in local_hosts or urlsplit(request.host_url).hostname not in local_hosts
            or (origin and origin.rstrip("/") != request.host_url.rstrip("/"))):
        return jsonify({"error": "模型设置只允许从本机页面修改。"}), 403
    if not request.is_json or (request.content_length or 0) > 16384:
        return jsonify({"error": "请提交有效的 JSON 模型配置。"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "模型配置格式不正确。"}), 400
    try:
        config = model_config.candidate(payload)
        checked = llm_client.test_connection(config)
        if not checked["ok"]:
            return jsonify(checked), 400
        model_config.save(config)
        return jsonify({**model_config.public_status(), **checked,
                        "message": "连接与工具调用测试通过，已保存，后续提问立即生效。"})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError:
        return jsonify({"error": "无法保存本机模型配置，请检查目录写入权限。"}), 500


@app.post("/api/ask")
def api_ask():
    """
    全市场独立问答。股票与日期从问题中识别，忽略旧客户端传入的页面 ticker。

    支持 GET 是为了方便用 curl 调试 —— 问答链路出问题时，能一行命令复现
    比什么都重要（这一路上踩过的坑，全都是靠手工复现定位的）。
    """
    payload = request.get_json(silent=True) or {}
    question = (payload.get("q") or request.args.get("q") or "").strip()
    force_rule = str(payload.get("rule", request.args.get("rule", ""))).lower() in ("1", "true", "yes")

    if not question:
        return jsonify({"error": "缺少 q 参数（要问的问题）"}), 400
    if len(question) > 500:
        return jsonify({"error": "问题太长了，请精简到 500 字以内"}), 400

    try:
        return jsonify(agent.ask(question, force_rule=force_rule))
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": f"问答失败：{exc}"}), 500


@app.get("/api/ask")
def api_ask_get():
    """同一个问答接口的 GET 形态，只为方便排查。"""
    return api_ask()


# ---------- 六、页面 ----------


@app.get("/api/market")
def api_market():
    """
    只报「美股现在什么状态 + 下次开盘还有多久」。

    前端用它决定刷新节奏（盘中 1 分钟、休市 10 分钟），
    也用来给用户一句解释：为什么 K 线最后一根是昨天。
    """
    return jsonify(
        {
            **market_clock.market_state(),
            "next_open": market_clock.next_open_hint(),
            "server_time": time.time(),
        }
    )


@app.get("/")
def index():
    return render_template("index.html")


def _port_in_use(host: str, port: int) -> bool:
    """
    端口是不是已经有人在监听。

    为什么必须自己查一遍，而不是让 `app.run()` 自己报错
    ------------------------------------------------
    **在 Windows 上它不会报错。** Werkzeug 给监听套接字设了 `SO_REUSEADDR`，
    而 Windows 对这个选项的语义和 Unix 不同：它允许第二个进程**绑到同一个端口**。
    于是会出现这种情况 ——

        · 你起第二个实例，终端照样打印 "Running on http://127.0.0.1:5173"
        · 浏览器却一直连着**第一个**（先绑的那个）进程
        · 你改了代码、重启了，看起来一切正常，页面上却还是旧行为

    这个症状会被当成「跑不起来」「改了不生效」「页面卡住」，但没有任何一条报错
    指向真正的原因。所以这里在启动前主动连一下：连得上就说明有人在，直接说清楚。
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _netstat_decode(raw) -> str:
    """把 `netstat` 的输出解成文本。

    中文 Windows 的 `netstat -ano` 输出是 **GBK**。`subprocess.run(text=True)`
    会按 UTF-8 解，直接抛 `UnicodeDecodeError: 0xbb`；异常被吞掉之后拿到 None，
    调用处再 `.splitlines()` 就是一句毫无信息量的 `AttributeError`。
    所以这里读原始字节，**先试 UTF-8 再试 GBK**，最后把坏字节替换掉也要拿到文本。

    为什么 UTF-8 放在前面：GBK 是个「几乎什么都收」的编码，拿它去解 UTF-8 字节
    通常不会报错，只会解出乱码；反过来 UTF-8 很严格，GBK 的汉字字节基本都过不了。
    所以先试严格的那个，纯 ASCII 也照样一次过。
    """
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _parse_netstat(raw, port: int) -> str | None:
    """从 netstat 文本里挑出监听 `port` 的那个 PID。抽成纯函数是为了能测。"""
    import re

    text = _netstat_decode(raw)
    # 端口后面必须跟空白：光用 `":5173" in line` 会让 51730 也算命中
    hit = re.compile(rf":{port}(?=\s)")
    for line in text.splitlines():
        if "LISTENING" not in line.upper() or not hit.search(line):
            continue
        m = re.search(r"(\d+)\s*$", line.strip())
        if m:
            return m.group(1)
    return None


def _pid_on_port(port: int) -> str | None:
    """尽力查出占用端口的 PID（只在 Windows 上有意义），查不到就返回 None。

    这个函数只是「帮用户少查一步」，任何异常都不该让启动流程崩掉。
    """
    import subprocess

    try:
        p = subprocess.run(["netstat", "-ano"], capture_output=True, timeout=5)
    except Exception:                                        # noqa: BLE001
        return None
    return _parse_netstat(p.stdout or b"", port)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="FilingLens —— 美股财报变化检测")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("FILINGLENS_PORT", "5173")),
                    help="监听端口（默认 5173，也可用环境变量 FILINGLENS_PORT）")
    ap.add_argument("--force", action="store_true",
                    help="端口被占时仍然启动（Windows 上会导致请求打到旧进程，慎用）")
    args = ap.parse_args()

    HOST = "127.0.0.1"
    PORT = args.port

    if _port_in_use(HOST, PORT) and not args.force:
        pid = _pid_on_port(PORT)
        print("=" * 64)
        print(f" 启动中止：端口 {PORT} 已经被占用了。")
        print("=" * 64)
        if pid:
            print(f" 占用它的进程 PID = {pid}（多半是上一次没退干净的 FilingLens）")
            print()
            print(" 三种处理方式，任选一种：")
            print(f"   1) 如果那个就是你刚才起的，直接打开 http://{HOST}:{PORT} 看"
                  "（可能只是开在别的窗口）")
            print(f"   2) 关掉它再重跑：  taskkill /PID {pid} /F")
            print(f"   3) 换个端口跑：    ./.venv/Scripts/python.exe app.py --port {PORT + 1}")
        else:
            print(" 查不到是哪个进程占的，直接换端口最省事：")
            print(f"   ./.venv/Scripts/python.exe app.py --port {PORT + 1}")
        print()
        print(" ⚠ 不要「再起一个算了」：Windows 允许两个进程绑同一端口，")
        print("   浏览器只会连先起的那个，表现是「跑起来了但页面没反应 / 改的代码不生效」。")
        print("=" * 64)
        raise SystemExit(1)

    print("=" * 60)
    print(f" FilingLens 启动中 → http://{HOST}:{PORT}")
    print(f" SEC 身份标识：{edgar_client.EDGAR_IDENTITY}")
    print(f" 海外代理：{quotes.PROXY or '（未配置，海外源会走直连）'}")
    print(f" 实时推送：盘中 {stream.feed.interval_ms} ms / 收盘后 "
          f"{stream.CLOSED_INTERVAL_MS} ms"
          f"（改 FILINGLENS_TICK_MS 可调；一次最多盯 {stream.MAX_TICKERS} 只）")
    print(f" 大模型增强：{'已启用' if llm_client.is_available() else '未启用（缺 API Key，客服走规则引擎）'}")
    print("=" * 60)
    # 预热和自检要十几秒，这段时间端口**还没开始监听**：此刻打开浏览器只会看到
    # 「无法访问此网站」。所以先说清楚在等什么，别让人以为起不来。
    print(" 正在预热数据源（约 10~20 秒，期间先别打开页面）…", flush=True)
    # 预热行情与 Nasdaq 连接池：这些第一次用都要好几秒，
    # 放在用户还没开口的时候做掉，避免第一问等十几秒
    stock_tools.warm_up()
    # 全市场代码索引（约 6956 只，首次建要几十秒）也放后台建：
    # 这样第一下搜索就有联想词，而不是等 50 秒、或只拿到联网那几条。
    # 建不完也不影响启动 —— 搜索会先回落到联网结果。
    try:
        symbol_index.ensure_async()
    except Exception:                                        # noqa: BLE001
        pass
    # 逐源自检。不阻断启动 —— 某个源挂了页面仍然能用其他部分，
    # 但会在这里先喊一声，省得用户看到空白页再来查。
    try:
        chk = http.selfcheck()
        print(f" 数据源自检：{chk['ok_count']}/{chk['total']} 可用")
        for name, info in chk["sources"].items():
            flag = "OK " if info.get("ok") else "XX "
            print(f"   {flag} {name:18s} {info.get('ms', '?'):>5} ms"
                  f"{'' if info.get('ok') else '  ' + str(info.get('error', ''))[:60]}")
    except Exception as exc:                                  # noqa: BLE001
        print(f" 数据源自检失败（不影响启动）：{exc}")
    print("=" * 60)
    print(f" 已就绪 → 打开浏览器访问 http://{HOST}:{PORT}", flush=True)
    print("=" * 60)
    # threaded=True 是 SSE 的前提：一个长连接会占住一个线程，
    # 单线程模式下它会把整个应用堵死（包括这个页面自己的其他请求）。
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
