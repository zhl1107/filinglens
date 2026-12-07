# -*- coding: utf-8 -*-
"""
实时推送模块的单元测试 —— **全离线**，不联网。

这个文件钉住的是「敢做秒级推送」所依赖的那几条硬性质。
它们全都不体现在「页面上数字在动」，而是体现在**没人看着的时候**：

  · **请求量不随关注数增长** —— 关注 1 只与关注 8 只都是一轮 1~2 个请求；
    这是整个架构的前提，一旦退化（比如某天有人改成「逐只取」），
    开三个标签页就是三倍压力，而且是静默的。
  · **慢订阅者不许拖住取数线程** —— 某个客户端卡住时，队列满了丢最旧，
    绝不能把后台线程阻塞在那里等它。
  · **锚点不过的报价一个 tick 都不发** —— 宁可页面显示「连接已断开」，
    也不能把来路可疑的价格一秒一个喂进去。那种数字会动、会闪，反而更像真的。
  · **推与拉两条路口径一致** —— SSE 和轮询降级必须走同一份取数与组装代码，
    否则会出现「一边说盘前、一边说收盘」。
  · **`_sina_miss` 亲和性记忆** —— 新浪批量认不了的代码连输两轮就改走腾讯，
    全部都是这种代码时，新浪那次请求被整个省掉。

其中「`make_tick` 用哪一个 session」那一条是**真实抓到的线上 bug**：
推送路径拿到的是 `parse_sina_batch()` 的原始报价（没有 `session` 键），
而 `pick_showing` 当时默认成 `"regular"`，于是盘前每个 tick 都推昨收价、
标签写着「收盘」—— 正好复现了用户最初投诉的「价格一直不变」。

跑法（不需要启动服务、不需要联网）：
    ./.venv/Scripts/python.exe tools/test_stream.py
"""

from __future__ import annotations

import queue
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import market_clock, quotes, stream  # noqa: E402

PASS = 0
FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> bool:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"✅ {label}" + (f"：{extra}" if extra else ""))
    else:
        FAIL += 1
        print(f"❌ {label}" + (f"：{extra}" if extra else ""))
    return ok


def fake_raw(name: str = "", source: str = "sina") -> dict:
    """造一份 `parse_sina_batch()` 出来的原始报价（**注意：没有 session 键**）。"""
    return {
        "last": 217.23, "change_pct": -1.84, "change": -4.07, "preclose": 221.30,
        "quote_time": "Oct 16 04:00PM EDT", "close_time": "Oct 16 04:00PM EDT",
        "volume": 127000000, "pre": None, "post": None,
        "name": name, "source": source,
    }


SHOW_PRE = {"session": "pre", "price": 217.49, "change_pct": 0.12, "change": 0.26,
            "base": 217.23, "label": "盘前", "time": "Oct 16 08:25AM EDT",
            "volume": 1630400}
SHOW_REG = {"session": "regular", "price": 217.23, "change_pct": -1.84,
            "change": -4.07, "base": 221.30, "label": "收盘",
            "time": "Oct 16 04:00PM EDT", "volume": None}


def drain(q: queue.Queue) -> list[dict]:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def main() -> int:
    print("=" * 60)
    print(" 实时推送单元测试（离线）")
    print("=" * 60)

    o_pick = quotes.pick_showing
    o_anchor = quotes.stream_anchor
    o_anchor_ok = quotes._anchor_ok
    o_sina_batch = quotes.fetch_sina_batch
    o_tc_batch = quotes.fetch_tencent_batch
    o_variant = stream._one_variant
    o_fetch_round = stream.fetch_round
    o_ensure = stream.QuoteFeed._ensure_thread

    R = fake_raw(name="英伟达")

    try:
        # ---------- 1. make_tick ----------
        print("\n【1】make_tick：口径取自 pick_showing，不是自己猜")
        quotes.pick_showing = lambda q: SHOW_PRE
        t = stream.make_tick(R, 1000.0)
        check(t["session"] == "pre" and t["price"] == 217.49 and t["label"] == "盘前",
              "盘前时段取的是盘前价与「盘前」标签", f"{t['session']} {t['price']} {t['label']}")
        check(t["src_time"] == "Oct 16 08:25AM EDT",
              "src_time 带出**源站自己的时刻**（只有分钟精度）", str(t["src_time"]))
        check(t["volume"] == 1630400,
              "延长时段的量用 extent 块自己的量", str(t["volume"]))
        check(t["regular_close"] == 217.23 and t["regular_pct"] == -1.84,
              "常规收盘价另存一份（页面要同时给两段）",
              f"{t['regular_close']} {t['regular_pct']}")
        check(t["name"] == "英伟达" and t["src"] == "sina",
              "带上中文名与来源（中文名只有腾讯给）", f"{t['name']}/{t['src']}")
        check(t["t"] == 1000.0, "t 是服务端取数时刻", str(t["t"]))

        quotes.pick_showing = lambda q: SHOW_REG
        t2 = stream.make_tick(R, 2000.0)
        check(t2["session"] == "regular" and t2["volume"] == 127000000,
              "常规时段用原始报价里的量（不是 extent 的空值）", str(t2["volume"]))
        check(t2["price"] == 217.23, "常规时段取 last", str(t2["price"]))

        # 这条是真实 bug 的回归：推送路径的原始报价里没有 session 键，
        # 一旦 make_tick 不经 pick_showing 而自己默认 regular，盘前就会推昨收价。
        calls = {"n": 0}

        def spy(q):
            calls["n"] += 1
            return SHOW_PRE

        quotes.pick_showing = spy
        stream.make_tick(fake_raw(), 1.0)
        check(calls["n"] == 1,
              "make_tick 每次都问 pick_showing（口径只有一份，不自己默认 session）")

        # ---------- 2. fetch_round 的三层 ----------
        print("\n【2】fetch_round：新浪批量 → 腾讯批量 → 逐只变体")
        quotes.fetch_sina_batch = lambda ts: ({x: R for x in ts}, [])
        batch, missing, made = stream.fetch_round(["NVDA", "AAPL"])
        check(made == 1 and set(batch) == {"NVDA", "AAPL"} and not missing,
              "① 新浪批量一轮覆盖全部（1 个请求）", f"made={made}")

        quotes.fetch_sina_batch = lambda ts: ({}, list(ts))
        quotes.fetch_tencent_batch = lambda ts: ({x: R for x in ts}, [])
        batch, missing, made = stream.fetch_round(["BRK.B"])
        check(made == 2 and "BRK.B" in batch and not missing,
              "② 新浪认不了 → 腾讯批量一次补齐（共 2 个请求）", f"made={made}")

        quotes.fetch_tencent_batch = lambda ts: ({}, list(ts))
        stream._one_variant = lambda x: R
        batch, missing, made = stream.fetch_round(["WEIRD"])
        check(made == 2 and "WEIRD" in batch,
              "③ 两家都不认 → 逐只试变体兜底", f"made={made}")

        stream._one_variant = lambda x: None
        batch, missing, made = stream.fetch_round(["WEIRD"])
        check(missing == ["WEIRD"], "变体也拿不到时如实报 missing", str(missing))

        # 上限
        seen: list[int] = []

        def cap_sina(ts):
            seen.append(len(ts))
            return {x: R for x in ts}, []

        quotes.fetch_sina_batch = cap_sina
        stream.fetch_round([f"T{i}" for i in range(12)])
        check(seen == [stream.MAX_TICKERS],
              f"一次最多取 {stream.MAX_TICKERS} 只（防止把整张榜单调进来）", str(seen))

        batch, missing, made = stream.fetch_round([])
        check(made == 0 and batch == {}, "空标的列表不发任何请求")

        # ---------- 3. _sina_miss 亲和性 ----------
        print("\n【3】_sina_miss：新浪不认的代码不要每轮白打一次")
        tally = {"sina": 0, "tc": 0}

        def t_sina(ts):
            tally["sina"] += 1
            return {}, list(ts)

        def t_tc(ts):
            tally["tc"] += 1
            return {x: R for x in ts}, []

        quotes.fetch_sina_batch, quotes.fetch_tencent_batch = t_sina, t_tc

        sina_miss: dict[str, int] = {}
        _, _, made1 = stream.fetch_round(["BRK.B"], sina_miss=sina_miss)
        check(sina_miss.get("BRK.B") == 1, "第 1 轮失败记 1 次", str(sina_miss))
        _, _, made2 = stream.fetch_round(["BRK.B"], sina_miss=sina_miss)
        check(sina_miss.get("BRK.B") == 2, "第 2 轮记 2 次（达到 MISS_LIMIT=2）", str(sina_miss))

        tally["sina"] = tally["tc"] = 0
        batch, _, made3 = stream.fetch_round(["BRK.B"], sina_miss=sina_miss)
        check(tally["sina"] == 0 and made3 == 1,
              "第 3 轮起**整个省掉新浪那次请求**（全是新浪不认的代码时退化成 1 次/轮）",
              f"sina={tally['sina']} made={made3}")
        check("BRK.B" in batch, "省掉新浪后仍然拿得到报价（走腾讯）")

        tally["sina"] = tally["tc"] = 0
        stream.fetch_round(["NVDA", "BRK.B"], sina_miss=sina_miss)
        check(tally["sina"] == 1 and tally["tc"] == 1,
              "混着看时新浪那次省不掉（必须留着拿延长时段），共 2 次/轮",
              f"sina={tally['sina']} tc={tally['tc']}")

        # 恢复：成功一次就把失败记忆清掉
        sina_miss2 = {"NVDA": 1}
        quotes.fetch_sina_batch = lambda ts: ({x: R for x in ts}, [])
        stream.fetch_round(["NVDA"], sina_miss=sina_miss2)
        check("NVDA" not in sina_miss2, "新浪这次成功了 → 失败记忆清空", str(sina_miss2))

        # 不传 sina_miss 时不记账也不崩（轮询降级那条路）
        _, _, made_n = stream.fetch_round(["NVDA"], sina_miss=None)
        check(made_n == 1, "sina_miss=None 时不记账，正常返回")

        # ---------- 4. Subscriber 不阻塞 ----------
        print("\n【4】Subscriber：队列满了丢最旧，绝不阻塞取数线程")
        sub = stream.Subscriber(["NVDA"])
        check(sub.tickers == {"NVDA"}, "记着自己的标的")
        for i in range(200):
            sub.send({"i": i})
        check(sub.q.qsize() == 200, "塞满 200 个不报错", str(sub.q.qsize()))
        t0 = time.time()
        sub.send({"i": 200})
        cost = time.time() - t0
        check(sub.q.qsize() == 200, "再塞一个不会让队列变长（丢最旧）", str(sub.q.qsize()))
        check(cost < 0.05, "send 不阻塞", f"{cost * 1000:.1f} ms")
        got = drain(sub.q)
        check(got[0]["i"] == 1 and got[-1]["i"] == 200,
              "丢的是最旧的那个，最新的还在", f"first={got[0]['i']} last={got[-1]['i']}")

        # ---------- 5. 锚点闸门 ----------
        print("\n【5】_emit：锚点不过的报价，一个 tick 都不发")
        stream.QuoteFeed._ensure_thread = lambda self: None
        feed = stream.QuoteFeed(interval_ms=1000)
        s1 = feed.subscribe(["NVDA"])
        quotes.pick_showing = lambda q: SHOW_REG
        quotes.stream_anchor = lambda t: 217.23

        quotes._anchor_ok = lambda q, a: (False, "报价与日 K 对不上")
        feed._emit("NVDA", R, time.time())
        snap = feed.snapshot("NVDA")
        check(snap["ticks"] == [] and snap["verified"] is False,
              "校验不过 → 缓冲里一个 tick 都没有", f"{len(snap['ticks'])} 个")
        evs = drain(s1.q)
        check(any(e.get("type") == "status" and e.get("state") == "unverified" for e in evs),
              "订阅者收到 unverified 状态（页面据此显示「连接异常」）")
        check(not any(e.get("type") == "tick" for e in evs),
              "订阅者一个 tick 都没收到")

        # 校验间隔内的第二次调用不做复检、也不发 tick
        feed._emit("NVDA", R, time.time() + 1)
        check(feed.snapshot("NVDA")["ticks"] == [],
              "校验不过的状态会一直挡着（不会因为过了 1 秒就放行）")
        check(not any(e.get("type") == "tick" for e in drain(s1.q)),
              "仍然没有 tick 漏出去")

        # 过了复检间隔、且这次校验通过 → 恢复推送
        quotes._anchor_ok = lambda q, a: (True, "与日 K 收盘价一致")
        feed._emit("NVDA", R, time.time() + stream.VERIFY_EVERY_SEC + 1)
        snap = feed.snapshot("NVDA")
        check(len(snap["ticks"]) == 1 and snap["verified"] is True,
              "复检通过后恢复推送", f"{len(snap['ticks'])} 个")
        evs = drain(s1.q)
        check(any(e.get("type") == "tick" for e in evs), "订阅者收到 tick")

        # 校验通过后，同一间隔内后续 tick 直接放行（不重复拉日 K）
        feed._emit("NVDA", R, time.time() + stream.VERIFY_EVERY_SEC + 2)
        check(len(feed.snapshot("NVDA")["ticks"]) == 2,
              "复检间隔内不再重复校验，tick 正常累积",
              f"{len(feed.snapshot('NVDA')['ticks'])} 个")

        # 没有锚点（日 K 取不到）→ 同样拦下
        feed2 = stream.QuoteFeed()
        feed2.subscribe(["TSLA"])
        quotes.stream_anchor = lambda t: None
        quotes._anchor_ok = lambda q, a: (False, "没有可用的日 K 收盘价做锚点")
        feed2._emit("TSLA", R, time.time())
        check(feed2.snapshot("TSLA")["ticks"] == [], "取不到日 K 锚点时也不放行")

        # ---------- 6. 批量上限与宽限期 ----------
        print("\n【6】订阅上限、宽限期、stats")
        feed3 = stream.QuoteFeed()
        s3 = feed3.subscribe([f"T{i}" for i in range(12)])
        check(len(s3.tickers) == stream.MAX_TICKERS,
              f"一个订阅最多盯 {stream.MAX_TICKERS} 只", str(len(s3.tickers)))

        feed3._touch("GONE")
        feed3._watched["GONE"]["last_seen"] = time.time() - stream.GRACE_SEC - 5
        check("GONE" not in feed3._want(),
              f"超过 {stream.GRACE_SEC} 秒没人看 → 不再取数（宽限期生效）")
        feed3._touch("GONE")
        check("GONE" in feed3._want(), "重新有人看 → 立刻回到取数清单")

        st3 = feed3.stats()
        for key in ("interval_ms", "subscribers", "watched", "buffer",
                    "sina_miss", "cycles", "upstream", "last_cost_ms"):
            if key not in st3:
                check(False, f"stats 暴露 {key}")
                break
        else:
            check(True, "stats 暴露了 interval_ms / subscribers / upstream / sina_miss 等")

        # ---------- 7. 推与拉口径一致 ----------
        print("\n【7】poll 与 _tick_round 走同一份组装代码（口径不会分叉）")
        quotes.pick_showing = lambda q: SHOW_PRE
        # 复位上一组留下的「总是拦下」的锚点桩，否则推送那条路会被闸门挡住
        quotes.stream_anchor = lambda t: 217.23
        quotes._anchor_ok = lambda q, a: (True, "与日 K 收盘价一致")
        stream.fetch_round = lambda syms, sina_miss=None: ({"NVDA": R}, [], 1)

        pull = stream.QuoteFeed()
        out = pull.poll(["NVDA"])
        check(out["ok"] and out["upstream_requests"] == 1 and out["missing"] == [],
              "poll 直接给出一份可用的 tick", str(out["upstream_requests"]))
        check("NVDA" in out["ticks"], "ticks 按标的索引")
        check(len(pull.snapshot("NVDA")["ticks"]) == 1,
              "poll 顺手入了缓冲（首屏拉到的与随后 SSE 推来的是连续的一条线）")

        push = stream.QuoteFeed()
        sp = push.subscribe(["NVDA"])
        push._tick_round(["NVDA"])
        evs = drain(sp.q)
        pushed = [e["tick"] for e in evs if e.get("type") == "tick"]
        check(len(pushed) == 1, "推送这条也产出了一个 tick", f"{len(pushed)} 个")
        check(set(pushed[0]) == set(out["ticks"]["NVDA"]),
              "两条路的 tick 字段完全一致（推与拉不会一个说盘前一个说收盘）",
              f"差异={set(pushed[0]) ^ set(out['ticks']['NVDA'])}")
        check(pushed[0]["session"] == out["ticks"]["NVDA"]["session"],
              "两条路挑中的 session 也一致",
              f"{pushed[0]['session']} vs {out['ticks']['NVDA']['session']}")

        # ---------- 8. shutdown ----------
        print("\n【8】shutdown：告知订阅者并清空")
        dying = stream.QuoteFeed()
        sd = dying.subscribe(["NVDA"])
        count_before = dying.stats()["subscribers"]
        dying.shutdown()
        check(count_before == 1 and dying.stats()["subscribers"] == 0,
              "订阅者被清空")
        evs = drain(sd.q)
        check(any(e.get("type") == "status" and e.get("state") == "closed" for e in evs),
              "订阅者收到 closed 状态", str(evs[-1] if evs else None))

        # ---------- 9. snapshot 的边界 ----------
        print("\n【9】snapshot：未知标的、缓冲上限")
        check(pull.snapshot("NOPE")["ticks"] == []
              and pull.snapshot("NOPE")["verified"] is None,
              "未知标的返回空缓冲而不是报错")
        check(pull.snapshot("NVDA")["interval_ms"] == pull.interval_ms,
              "snapshot 带上推送间隔（页面据此写「约 N 秒一推」）")
        # ---------- 10. 取数节奏 ----------
        print("\n【10】取数节奏：盘中 0.5 秒，收盘后自动降频")
        # 用户反馈「1 秒太久了，得 0.5 秒」。改成 0.5 秒的安全依据：
        # 每轮只有 1 个批量上游请求、实测 ~40ms 耗时，2 次/秒完全扛得住。
        # 但收盘后价格已定格，继续 0.5 秒一取是纯浪费 —— 所以要有降频。
        check(stream.DEFAULT_INTERVAL_MS == 400,
              "默认取数间隔是 400ms", str(stream.DEFAULT_INTERVAL_MS))
        check(stream.CLOSED_INTERVAL_MS >= 1000,
              "收盘后间隔明显更长", str(stream.CLOSED_INTERVAL_MS))
        # 400ms 的上限由数据源决定，不是我们能调出来的：
        # 实测源站时间戳约 3.6 秒才推进一次（新浪），压到 400ms 只是
        # 把「源站一变我们就看到」的延迟压到 0.4 秒内，不会让价格动得更勤。
        check(stream.DEFAULT_INTERVAL_MS >= 300,
              "间隔不能低到无意义（源站刷新粒度约 3.6 秒）",
              str(stream.DEFAULT_INTERVAL_MS))

        o_state = market_clock.market_state
        pace = stream.QuoteFeed(interval_ms=400)
        try:
            for st in ("pre", "open", "post"):
                market_clock.market_state = lambda st=st: {"state": st, "label": st}
                check(pace._pace_ms() == 400, f"{st} 时保持 400ms", str(pace._pace_ms()))
            market_clock.market_state = lambda: {"state": "closed", "label": "收盘"}
            closed_pace = pace._pace_ms()
            check(closed_pace == stream.CLOSED_INTERVAL_MS,
                  f"closed 时降到 {stream.CLOSED_INTERVAL_MS}ms", str(closed_pace))

            # market_clock 自己炸掉时不能把推送线程也弄挂：退回配置间隔即可
            def _boom():
                raise RuntimeError("clock down")

            market_clock.market_state = _boom
            check(pace._pace_ms() == 400, "市场状态取不到时退回配置间隔（不能抛）",
                  str(pace._pace_ms()))
        finally:
            market_clock.market_state = o_state

        check(pace.stats()["interval_ms"] == pace._pace_ms(),
              "stats 报的是当前生效间隔，不是配置值")
        check(pace.stats()["configured_interval_ms"] == 400,
              "stats 同时给出配置值，便于排查")

        # ---------- 11. 只要还有订阅者，就必须继续取数 ----------
        print("\n【11】订阅期间必须一直取数（曾经的「20 秒后静默停摆」bug）")
        # 原 bug：`_want()` 只看 `last_seen + GRACE_SEC`，而 SSE 订阅之后
        # 没有任何调用去更新 `last_seen`。于是连接建立 20 秒后 `_want()` 返回空，
        # 后台线程彻底停止取数 —— 页面数字从此不动，直到用户切标的。
        # 用户原话「半天不动」就是这个。
        keep = stream.QuoteFeed(interval_ms=400)
        sub_keep = keep.subscribe(["NVDA", "MU"])
        try:
            with keep._lock:
                want_now = keep._want()
            check(set(want_now) == {"NVDA", "MU"}, "刚订阅时两只要取", str(want_now))

            # 把 last_seen 拨到很久以前（模拟「已连接超过 20 秒、没人再 touch」）
            with keep._lock:
                for st in keep._watched.values():
                    st["last_seen"] = time.time() - (stream.GRACE_SEC * 10)
                want_stale = keep._want()
            check(set(want_stale) == {"NVDA", "MU"},
                  "订阅者还在，就必须继续取数（不能因为 last_seen 老就停）",
                  str(want_stale))

            # 订阅者退出后，仍要给 GRACE_SEC 的缓冲。
            # 先把 last_seen 复位：上一步为了模拟「连了很久」把它拨老了，
            # 不复位的话这里测的是「宽限期已过」，而不是「刚退订」。
            with keep._lock:
                for st in keep._watched.values():
                    st["last_seen"] = time.time()
            keep.unsubscribe(sub_keep)
            with keep._lock:
                want_after = keep._want()
            check(set(want_after) == {"NVDA", "MU"},
                  "刚退订还在宽限期内，继续取", str(want_after))

            # 宽限期也过了、也没人订阅 → 可以停
            with keep._lock:
                for st in keep._watched.values():
                    st["last_seen"] = time.time() - (stream.GRACE_SEC * 10)
                want_gone = keep._want()
            check(want_gone == [], "无订阅且宽限期已过 → 停止取数（省配额）",
                  str(want_gone))
        finally:
            keep.shutdown()
    finally:
        quotes.pick_showing = o_pick
        quotes.stream_anchor = o_anchor
        quotes._anchor_ok = o_anchor_ok
        quotes.fetch_sina_batch = o_sina_batch
        quotes.fetch_tencent_batch = o_tc_batch
        stream._one_variant = o_variant
        stream.fetch_round = o_fetch_round
        stream.QuoteFeed._ensure_thread = o_ensure

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
