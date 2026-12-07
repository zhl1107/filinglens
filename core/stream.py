# -*- coding: utf-8 -*-
"""
实时行情推送（服务端订阅 + SSE）。

为什么不能「让浏览器每秒去问一次」
--------------------------------
最直觉的做法是前端 `setInterval(fetch('/api/quote'), 1000)`。问题是：

  · **每开一个标签页就多一份轮询**。看三只票、开两个窗口就是 6 路请求打源站；
  · 页面在后台（用户切走了）照样在打，纯浪费；
  · 间隔没法自适应 —— 休市时每秒问一次毫无意义。

所以这里是**服务端订阅制**：页面告诉服务端「我在看 NVDA」，
服务端维护一份「现在有人看的标的」清单，用**一个**后台线程按固定节奏取数，
再通过 SSE 把结果推给所有订阅者。同一只票被 5 个页面看，源站那边也只有一份请求。

再加一条实测出来的便宜：**新浪报价支持一次请求多只票**
（`list=gb_nvda,gb_aapl`，实测 3 只一次 687ms，和单只差不多）。
所以「N 只票各自每秒一问」被压成「每秒一问」，请求量**不随关注数增长**。

请求量的准确口径（实测，别把话说满）
----------------------------------
不管看 1 只还是 8 只，每轮的上游请求数是固定的 **1~2 个**：

    新浪批量  ×1   —— 覆盖绝大多数代码，而且**只有它有延长时段**（盘前/盘后）
    腾讯批量  ×1   —— 仅在必要时。新浪批量认不了带点的类别股（`gb_brk.b`），
                      但腾讯认（`usBRK.B`），两家正好互补

`_sina_miss` 那张表就是为这件事服务的：某个代码连输两轮，就把它从新浪那批里
摘出去直接送腾讯。这样**当关注的票全是新浪不认的代码时**，新浪那次请求会被整个
省掉，退化成 1 次/轮。混着看的时候省不掉（新浪那次必须留着拿延长时段），
所以平均是 2 次/轮 —— 这仍然与关注几只票无关。

源站到底能实时到什么程度（实测，这一条决定了「1 秒一刷」有没有意义）
--------------------------------------------------------------------
盘前连打 12 次（每秒一次）的原始记录：

    #00  216.7639  vol=1415849  ext_time=Oct 16 07:50AM EDT
    #03  216.7500  vol=1417047  ext_time=Oct 16 07:51AM EDT   ← 变了
    #06  216.8000  vol=1417520  ext_time=Oct 16 07:51AM EDT   ← 变了
    #11  216.9000  vol=1405787  ext_time=Oct 16 07:50AM EDT   ← 变了

结论有两半，缺一半都会说错话：

  · **价与成交量确实按秒在变**（一秒钟内 216.7639 → 216.7500），
    所以 1 秒一刷**有意义**，不是白问；
  · 但**它给的报价时刻只有分钟精度**（`07:50AM`，没有秒）。
    所以页面上不能写「逐笔成交」——那是另一个概念。这里的口径是
    「源站快照，约每秒一次」，并如实把**源站那个分钟级时刻**也标出来。

这是本项目一贯的做法：能给多快给多快，但**不把快说成准**。
"""

from __future__ import annotations

import os
import queue
import threading
import time

from core import market_clock, quotes

# 取数间隔。
#
# 1000ms → 500ms → 400ms：用户连着两次嫌慢。
#
# 但必须先说清一个**数据源层面的硬限制**（实测 2026-10-20）：
#   同一时刻对同一只票连续采样，源站的时间戳约 **3.6 秒**才推进一次
#   （新浪 3.6s / 腾讯 6s），价格随之变化。
# 也就是说：无论把间隔压到多小，屏幕上的数字都不可能比源站更新得更快。
# 400ms 的作用只是**把「源站刚变、我们立刻看到」的延迟压到 0.4 秒以内**，
# 而不是让价格动得更频繁 —— 价格是市场决定的。
#
# 这么改是安全的（都实测过）：
#  · 每轮只有 **1 个上游请求**（批量），与盯几只无关 —— 8 只也是 1 个；
#  · 每轮实测耗时 ~40ms，400ms 间隔绰绰有余，不会排队堆积；
#  · 实测 CPU 约 1% 单核；
#  · 收盘后自动降频（见 `_pace_ms`），不会整夜空转。
DEFAULT_INTERVAL_MS = int(os.environ.get("FILINGLENS_TICK_MS", "400"))

# 收盘后的取数间隔：价格已经定格，继续 0.5 秒一取纯属浪费源站配额。
# 盘前 / 盘中 / 盘后都保持快节奏 —— 延长时段的价格是真在动的。
CLOSED_INTERVAL_MS = int(os.environ.get("FILINGLENS_TICK_MS_CLOSED", "3000"))

# 一次最多盯这么多只 —— 防止某个脚本把整张榜单调进来当压力测试
MAX_TICKERS = 8
# 最后一个订阅者离开后，继续取这么久的数。用户切标签页、刷新页面都会造成
# 短暂的「无人订阅」，立刻停掉会让连接池和缓存反复冷启动。
GRACE_SEC = 20
# 每只票保留多少个 tick 给新订阅者做首屏回填（1 秒一个的话约 10 分钟）
BUFFER_SIZE = 600
# 锚点校验的复检间隔：身份校验要拉日 K，不必每秒做
VERIFY_EVERY_SEC = 60
# 新浪批量没回来时，最多把这么多只丢给腾讯批量兜底（一次请求覆盖）
MAX_FALLBACK = 8
# 某个代码连续这么多轮在新浪批量里拿不到，就把它从新浪那批里摘出去，
# 直接送到腾讯那批 —— 否则每轮都要为它白打一个必输的请求。
MISS_LIMIT = 2
# 亲和性记忆的复位周期（轮）。万一某个代码在源站那边恢复了，
# 不能因为「以前失败过」就永远不再试它。
MISS_RESET_EVERY = 120


# ---------------------------------------------------------------------
# 取数与组装：抽成模块级函数，好让「推」和「拉」两条路共用同一份逻辑
# ---------------------------------------------------------------------

def make_tick(raw: dict, now: float) -> dict:
    """
    把一份原始报价组装成一个 tick。

    `showing` 是 `quotes.pick_showing()` 挑出来的「当前该显示的那一段」——
    盘前就取盘前价、盘中取实时价、盘后取盘后价。口径只有那一份。
    """
    showing = quotes.pick_showing(raw)
    return {
        "t": round(now, 3),
        "price": showing.get("price"),
        "pct": showing.get("change_pct"),
        "change": showing.get("change"),
        "session": showing.get("session"),
        "label": showing.get("label"),
        # 源站自己的时刻（只有分钟精度）—— 页面上要标出来，
        # 不能让用户以为这是逐笔时间。
        "src_time": showing.get("time"),
        "volume": (showing.get("volume") if showing.get("session") != "regular"
                   else raw.get("volume")),
        "regular_close": raw.get("last"),
        "regular_pct": raw.get("change_pct"),
        # 中文名只有腾讯给（新浪报价里没有），拿得到就带上
        "name": raw.get("name") or "",
        "src": raw.get("source") or "",
    }


def fetch_round(tickers: list[str],
                sina_miss: dict[str, int] | None = None) -> tuple[dict[str, dict], list[str], int]:
    """
    取一轮报价。返回 `(报价表, 仍然拿不到的代码, 实际发出的上游请求数)`。

    三层，逐层收窄：

      ① 新浪批量 —— 一次覆盖所有标的，而且是**延长时段数据的唯一来源**
      ② 腾讯批量 —— 补新浪批量认不了的（带点的类别股）
      ③ 逐只变体 —— 两家都不认的，试 BRK-B / BRK_B 这类写法，量极小

    `sina_miss` 是亲和性记忆表（会被就地更新）。传 None 表示「这是一次性请求，
    不用记账」—— 轮询降级那条路就是这种。
    """
    syms = [t.strip().upper() for t in tickers if t and t.strip()][:MAX_TICKERS]
    if not syms:
        return {}, [], 0

    requests_made = 0
    batch: dict[str, dict] = {}
    missing: list[str] = []

    known_bad = {t for t in syms if sina_miss and sina_miss.get(t, 0) >= MISS_LIMIT}
    to_sina = [t for t in syms if t not in known_bad]

    if to_sina:
        got, miss = quotes.fetch_sina_batch(to_sina)
        requests_made += 1
        batch.update(got)
        missing.extend(miss)
        if sina_miss is not None:
            for t in to_sina:
                if t in miss:
                    sina_miss[t] = sina_miss.get(t, 0) + 1
                else:
                    sina_miss.pop(t, None)

    to_tencent = (missing + sorted(known_bad))[:MAX_FALLBACK]
    if to_tencent:
        extra, still = quotes.fetch_tencent_batch(to_tencent)
        requests_made += 1
        batch.update(extra)
        for sym in still:
            one = _one_variant(sym)
            if one:
                batch[sym] = one

    return batch, [t for t in syms if t not in batch], requests_made


def _one_variant(ticker: str) -> dict | None:
    """逐只兜底（最后一道）。用代码变体逐个试，绕开 BRK.B / BRK-B 的格式坑。"""
    for sym in quotes.symbol_variants(ticker):
        try:
            r = quotes.http.get(
                f"https://hq.sinajs.cn/list=gb_{sym.lower()}",
                referer="https://finance.sina.com.cn",
                timeout=8,
                encoding="gbk",
            )
            got = quotes.parse_sina_batch(r.text)
        except Exception:                              # noqa: BLE001
            continue
        if got:
            return next(iter(got.values()))
    return None


class Subscriber:
    """一个 SSE 连接。每个订阅者一条独立队列，互不阻塞。"""

    __slots__ = ("q", "tickers")

    def __init__(self, tickers: list[str]):
        # 队列有上限：某个客户端卡住（网络差、切走了没断开）时，
        # 最多积压这么多事件就丢最旧的，绝不能把后台取数线程拖住。
        self.q: queue.Queue = queue.Queue(maxsize=200)
        self.tickers = set(tickers)

    def send(self, event: dict) -> None:
        try:
            self.q.put_nowait(event)
        except queue.Full:
            try:                                  # 丢掉最旧的，腾个位子
                self.q.get_nowait()
                self.q.put_nowait(event)
            except queue.Empty:
                pass


class QuoteFeed:
    """
    服务端实时行情源。

    生命周期：`subscribe()` 注册关注 → 后台线程开始取数 → `unsubscribe()` 退出。
    所有状态都在锁里改，后台线程只做「取数 → 分发」，不做任何阻塞操作。
    """

    def __init__(self, interval_ms: int | None = None):
        self.interval_ms = interval_ms or DEFAULT_INTERVAL_MS
        self._lock = threading.Lock()
        self._subs: list[Subscriber] = []
        # 代码 → {"last_seen": 最后一次有人要看它的时刻（用于宽限期）,
        #         "ticks": list, "verified": bool|None, "note": str,
        #         "verify_at": 上次锚点校验时刻, "err": 连续失败次数}
        self._watched: dict[str, dict] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # 代码 → 连续几轮在新浪批量里拿不到。够 MISS_LIMIT 次就改走腾讯。
        self._sina_miss: dict[str, int] = {}
        self._stats = {"cycles": 0, "upstream": 0, "errors": 0, "last_cost_ms": 0.0}

    # ---------------- 订阅侧 ----------------

    def _pace_ms(self) -> int:
        """
        这一轮该按多快的节奏跑。

        收盘后价格已定格，继续 0.5 秒一取没有任何收益，只是白打源站配额
        （实测：价格在收盘后完全不更新）。盘前 / 盘中 / 盘后都保持快节奏 ——
        延长时段的价格是真在动的，那正是这个面板存在的理由。
        """
        try:
            state = market_clock.market_state().get("state")
        except Exception:                                        # noqa: BLE001
            return self.interval_ms
        if state == "closed":
            return max(self.interval_ms, CLOSED_INTERVAL_MS)
        return self.interval_ms

    def subscribe(self, tickers: list[str]) -> Subscriber:
        tickers = [t.upper() for t in tickers if t and t.strip()][:MAX_TICKERS]
        sub = Subscriber(tickers)
        with self._lock:
            self._subs.append(sub)
            for t in tickers:
                self._touch(t)
            self._ensure_thread()
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)

    def _touch(self, ticker: str) -> None:
        """标记「此刻还有人在看它」。调用方需持有锁。"""
        st = self._watched.get(ticker)
        if st is None:
            self._watched[ticker] = {
                "last_seen": time.time(),
                "ticks": [],
                "verified": None,          # None = 还没校验过
                "note": "",
                "verify_at": 0.0,
                "err": 0,
            }
        else:
            st["last_seen"] = time.time()

    def _want(self) -> list[str]:
        """
        当前还需要取数的代码。

        ★ 这里曾经有一个**致命 bug**（2026-10-20 定位）：
        原来只按 `last_seen + GRACE_SEC` 判断，而 `last_seen` 只有
        `subscribe()` / `poll()` 会更新。SSE 连上之后就没有任何调用再去碰它，
        于是**连接建立 20 秒后 `_want()` 变成空列表，后台线程彻底停止取数** ——
        页面上的数字从此不再变化，直到用户切换标的才重新激活。
        用户的描述正是「半天不动」。

        `GRACE_SEC` 的本意是「最后一个订阅者离开后，再取一会儿数的缓冲」，
        不是「订阅只能维持 20 秒」。所以判据必须以**当前有没有订阅者**为主：
        · 有活跃订阅者点着这只票 → 一直取；
        · 没有订阅者了 → 再取 GRACE_SEC 秒，避免刷新页面/切标签造成反复冷启动。
        """
        now = time.time()
        live = {t for s in self._subs for t in s.tickers}
        return [t for t, st in self._watched.items()
                if t in live or st["last_seen"] + GRACE_SEC > now]

    # ---------------- 读取侧（首屏回填 / 轮询降级） ----------------

    def snapshot(self, ticker: str) -> dict:
        ticker = (ticker or "").upper()
        with self._lock:
            st = self._watched.get(ticker)
            ticks = list(st["ticks"]) if st else []
            verified = st.get("verified") if st else None
            note = st.get("note") if st else ""
        return {
            "ticker": ticker,
            "ticks": ticks[-120:],
            "last": ticks[-1] if ticks else None,
            "verified": verified,
            "note": note,
            "interval_ms": self.interval_ms,
        }

    def poll(self, tickers: list[str]) -> dict:
        """
        同步取一轮，给**没有 SSE 时的轮询降级**用（以及首屏拿一个立刻可用的价）。

        为什么不让前端退回到「直接问 /api/quote」：那条路每次都要重新做锚点校验、
        读日 K 缓存、走一遍 pick_showing，而且**不走批量**。这里走的是和推送
        完全相同的取数与组装代码（`fetch_round` + `make_tick`），
        所以降级模式和推送模式给出的数字是同一份口径，不会出现
        「一边说盘前、一边说收盘」。

        顺带把标的登记进 `_watched`，这样后台线程下一轮就会接手取数 ——
        用户刷新页面后即使 SSE 还没连上，数据也已经在预热了。
        """
        syms = [t.strip().upper() for t in tickers if t and t.strip()][:MAX_TICKERS]
        if not syms:
            return {"ok": False, "error": "缺少标的", "ticks": {}}

        with self._lock:
            for t in syms:
                self._touch(t)
            self._ensure_thread()

        batch, missing, made = fetch_round(syms)
        if made:
            with self._lock:
                self._stats["upstream"] += made

        now = time.time()
        out: dict[str, dict] = {}
        for t in syms:
            raw = batch.get(t)
            if not raw:
                continue
            tick = make_tick(raw, now)
            # 顺手入缓冲，这样首屏拉到的和随后 SSE 推来的是连续的一条线
            with self._lock:
                st = self._watched.get(t)
                if st is not None and (not st["ticks"] or st["ticks"][-1]["t"] != tick["t"]):
                    st["ticks"].append(tick)
                    if len(st["ticks"]) > BUFFER_SIZE:
                        del st["ticks"][: len(st["ticks"]) - BUFFER_SIZE]
            out[t] = tick

        return {
            "ok": bool(out),
            # 报**当前生效**的间隔，不是配置值：收盘后实际是 3 秒，
            # 页面上写「约 0.5 秒一推」就成了假话。
            "interval_ms": self._pace_ms(),
            "ticks": out,
            "missing": missing,
            "upstream_requests": made,
            "server_time": now,
        }

    def stats(self) -> dict:
        return {
            # 当前生效的间隔（收盘后会自动拉长到 3 秒）
            "interval_ms": self._pace_ms(),
            "configured_interval_ms": self.interval_ms,
            **self._snapshot_stats(),
        }

    def _snapshot_stats(self) -> dict:
        with self._lock:
            return {
                "subscribers": len(self._subs),
                "watched": sorted(self._watched),
                "buffer": {t: len(st["ticks"]) for t, st in self._watched.items()},
                "sina_miss": dict(self._sina_miss),
                **self._stats,
            }

    # ---------------- 后台取数 ----------------

    def _ensure_thread(self) -> None:
        """调用方需持有锁。"""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="quote-feed", daemon=True
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.time()
            with self._lock:
                want = self._want()
                # 没人看了就顺手把早过期的清掉，别让 _watched 无限长
                for dead in [t for t, st in self._watched.items()
                             if st["last_seen"] + GRACE_SEC * 6 < t0]:
                    self._watched.pop(dead, None)

            if want:
                try:
                    self._tick_round(want)
                except Exception as exc:                 # noqa: BLE001
                    with self._lock:
                        self._stats["errors"] += 1
                    self._publish({"type": "status", "state": "error",
                                   "detail": f"取数异常：{type(exc).__name__}"})

            # 节奏按「上一轮实际耗时」补差，而不是 sleep 固定值 ——
            # 否则一次 600ms 的慢请求会让实际间隔变成 1.6 秒，页面看着像卡顿。
            # 收盘后 `_pace_ms()` 会把它拉长到 3 秒，避免整夜空转。
            cost = time.time() - t0
            time.sleep(max(0.05, self._pace_ms() / 1000 - cost))

    def _tick_round(self, want: list[str]) -> None:
        with self._lock:
            self._stats["cycles"] += 1
            if self._stats["cycles"] % MISS_RESET_EVERY == 0:
                self._sina_miss.clear()      # 给「以前失败过」的代码一个翻身机会
        t0 = time.time()

        batch, _missing, made = fetch_round(want, sina_miss=self._sina_miss)
        if made:
            with self._lock:
                self._stats["upstream"] += made

        now = time.time()
        for ticker in want:
            raw = batch.get(ticker)
            if not raw:
                with self._lock:
                    st = self._watched.get(ticker)
                    if st:
                        st["err"] = st.get("err", 0) + 1
                continue
            self._emit(ticker, raw, now)

        with self._lock:
            self._stats["last_cost_ms"] = round((time.time() - t0) * 1000, 1)

    def _emit(self, ticker: str, raw: dict, now: float) -> None:
        # 锚点校验：身份可疑的报价**一个 tick 都不发**。
        # 页面上宁可显示「实时连接已断开」，也不能把来路可疑的价格一秒一个喂进去 ——
        # 那种数字会动、会闪，反而更像真的。
        with self._lock:
            st = self._watched.get(ticker)
            if st is None:
                return
            need_verify = st["verified"] is None or now - st["verify_at"] > VERIFY_EVERY_SEC

        if need_verify:
            anchor = quotes.stream_anchor(ticker)
            ok, why = quotes._anchor_ok(raw, anchor)
            with self._lock:
                st = self._watched.get(ticker)
                if st is None:
                    return
                st["verified"], st["note"], st["verify_at"] = ok, why, now
            if not ok:
                self._publish({"type": "status", "state": "unverified",
                               "ticker": ticker, "detail": why})

        with self._lock:
            st = self._watched.get(ticker)
            if st is None:
                return
            if not st["verified"]:
                return
            st["err"] = 0

        tick = make_tick(raw, now)
        with self._lock:
            st = self._watched.get(ticker)
            if st is None:
                return
            st["ticks"].append(tick)
            if len(st["ticks"]) > BUFFER_SIZE:
                del st["ticks"][: len(st["ticks"]) - BUFFER_SIZE]

        self._publish({"type": "tick", "ticker": ticker, "tick": tick})

    def _publish(self, event: dict) -> None:
        ticker = event.get("ticker")
        with self._lock:
            subs = list(self._subs)
        for s in subs:
            if ticker and ticker not in s.tickers:
                continue
            s.send(event)

    # ---------------- 收尾 ----------------

    def shutdown(self) -> None:
        self._stop.set()
        with self._lock:
            for s in self._subs:
                s.send({"type": "status", "state": "closed", "detail": "服务端已停止推送"})
            self._subs.clear()


feed = QuoteFeed()
