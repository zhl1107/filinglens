# -*- coding: utf-8 -*-
"""
新闻层的单元测试 —— **全离线**，不联网。

新闻层是三条源拼起来的（SEC 事件 / 新浪中文流 / Nasdaq 英文），
最容易出错的地方不是「网络通不通」，而是**过滤与合并的口径**：
  · `9.01`（财务报表与附件）几乎每份 8-K 都带，不过滤的话页面上每条事件
    都显示「财务报表与附件」，信息量为零；
  · 拉丁检索词不加词边界，`Meta` 会命中 `Metaverse`、`AMD` 会命中 `AMDOCS`；
  · 留档的过期必须按**条目自己的发布时刻**算，否则一条挂很久的新闻会因为
    每轮都命中而被无限续命；
  · 合并是「不去重」，因为三家报道同一件事的口径不同，合并等于替用户选了一版。

这些全部可以用构造数据钉死。真源连通性见 `tools/test_stock_tools.py`
与 `uicheck/realtime.mjs`。

跑法（不需要启动服务、不需要联网）：
    ./.venv/Scripts/python.exe tools/test_news.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import news  # noqa: E402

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


def wire(*rows) -> dict:
    """造一份和 `us_wire()` 同形状的流。"""
    items = []
    for title, ts, docid, media in rows:
        items.append({
            "docid": docid, "ts": ts,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
            "title": title, "intro": "", "media": media,
            "url": f"https://finance.sina.com.cn/{docid}",
        })
    items.sort(key=lambda x: x["ts"], reverse=True)
    return {"items": items, "at": time.time(), "cached": False, "error": ""}


def main() -> int:
    print("=" * 60)
    print(" 新闻层单元测试（离线）")
    print("=" * 60)

    # ---------- 1. Item 映射 ----------
    print("\n【1】8-K 法定 Item 编号 → 中文标签")
    for no, want in (("1.01", "签订重大协议"), ("1.03", "破产或接管"),
                     ("2.02", "发布经营业绩（财报）"), ("2.05", "退出或处置活动相关成本（重组）"),
                     ("3.01", "退市或不符合持续上市标准通知"), ("4.01", "更换审计师"),
                     ("5.02", "董事或高管变动"), ("9.01", "财务报表与附件")):
        got = news._ITEM_LABEL.get(no)
        check(got == want, f"{no} → {want}", str(got))
    check(len(news._ITEM_LABEL) >= 20, "映射表覆盖足够全", f"{len(news._ITEM_LABEL)} 条")
    check("9.01" in news._ITEM_NOISE, "9.01 被列入噪声（必须过滤）")

    # ---------- 2. _clean ----------
    print("\n【2】_clean：去标签、解实体、压空白")
    check(news._clean("  <b>英伟达</b>  发布 &amp; 财报 ") == "英伟达 发布 & 财报",
          "HTML 标签与实体都被清掉",
          repr(news._clean("  <b>英伟达</b>  发布 &amp; 财报 ")))
    check(news._clean("") == "" and news._clean(None) == "",
          "空值与 None 不崩")

    # ---------- 3. _rx_for 词边界 ----------
    print("\n【3】_rx_for：拉丁词加词边界，中文走子串，单字符放弃")
    rx = news._rx_for("Meta")
    check(rx is not None and rx.search("Meta Platforms beats") is not None,
          "Meta 能命中正常标题")
    check(rx.search("The Metaverse is coming") is None,
          "Meta **不**命中 Metaverse（词边界生效）")
    rx_amd = news._rx_for("AMD")
    check(rx_amd.search("AMDOCS reports") is None,
          "AMD **不**命中 AMDOCS（词边界生效）")
    check(rx_amd.search("amd rises") is not None, "词边界不影响大小写不敏感")
    rx_cn = news._rx_for("英伟达")
    check(rx_cn is not None and rx_cn.search("英伟达股价大涨") is not None,
          "中文走子串匹配")
    check(news._rx_for("F") is None and news._rx_for("") is None,
          "单字符/空词返回 None（做子串等于全命中）")
    check(news._rx_for("BRK.B") is not None
          and news._rx_for("BRK.B").search("BRK.B jumps") is not None,
          "带点的代码也能编译（re.escape 不会炸）")

    # ---------- 4. _match_terms ----------
    print("\n【4】_match_terms：词表去重、顺序与匹配式对齐")
    terms, rxs = news._match_terms("NVDA", ["英伟达", "nvda", "", "  "])
    check(terms == ["NVDA", "英伟达"], "代码在前、中文名在后，且大小写去重", str(terms))
    check(len(rxs) == 2, "匹配式和词表一一对应", f"{len(rxs)} 个")
    terms2, rxs2 = news._match_terms("F", [])
    check(terms2 == [] and rxs2 == [], "单字符代码且无中文名 → 词表为空")

    # ---------- 5. _sec_events 过滤 ----------
    print("\n【5】_sec_events：9.01 被过滤，空条目要有兜底标题")
    orig_events = news.edgar_client.recent_events
    try:
        news.edgar_client.recent_events = lambda t, limit=12: [
            {"form": "8-K", "date": "2026-10-01", "items": ["2.02", "9.01"],
             "url": "u1", "description": "业绩"},
            {"form": "8-K", "date": "2026-09-20", "items": ["5.02"],
             "url": "u2", "description": "高管"},
            {"form": "8-K", "date": "2026-09-10", "items": ["9.01"],
             "url": "u3", "description": "附件"},
            {"form": "8-K", "date": "2026-09-01", "items": [],
             "url": "u4", "description": ""},
        ]
        news.drop_cache()
        out = news._sec_events("NVDA", 10)
        items = out["items"]
        check(len(items) == 4, "四份报告都返回", f"{len(items)} 条")
        check(items[0]["title"] == "发布经营业绩（财报）",
              "2.02+9.01 → 只显示「发布经营业绩（财报）」", items[0]["title"])
        check(items[0]["items"] == ["2.02"], "9.01 从 items 列表里也去掉了",
              str(items[0]["items"]))
        check(items[1]["title"] == "董事或高管变动", "5.02 映射正确", items[1]["title"])
        check(items[2]["title"] == "8-K 提交" and items[2]["items"] == [],
              "只有 9.01 时退化成「8-K 提交」，不留空标题", items[2]["title"])
        check(items[3]["title"] == "8-K 提交", "完全没有 items 时也兜底", items[3]["title"])
        check(all("9.01" not in (x.get("title") or "") for x in items),
              "任何一条标题里都不出现「财务报表与附件」")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "_sec_events 过滤", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        news.edgar_client.recent_events = orig_events
        news.drop_cache()

    # ---------- 6. 服务端过滤 ----------
    print("\n【6】sina_news：从共用流里挑出这一只票的条目")
    now = time.time()
    try:
        news._sina_keep.clear()
        w = wire(
            ("英伟达发布新一代芯片，股价盘前大涨", now - 60, "d1", "新浪财经"),
            ("苹果宣布回购计划", now - 120, "d2", "华尔街见闻"),
            ("NVDA 获多家投行上调目标价", now - 180, "d3", "财联社"),
            ("美联储维持利率不变", now - 240, "d4", "新浪财经"),
            ("英伟达供应链传出扩产消息", now - 300, "d5", "新浪财经"),
        )
        out = news.sina_news("NVDA", names=["英伟达"], limit=8, wire=w)
        titles = [x["title"] for x in out["items"]]
        check(len(titles) == 3, "命中 3 条（两条中文名 + 一条代码）", str(len(titles)))
        check("苹果宣布回购计划" not in titles and "美联储维持利率不变" not in titles,
              "无关的条目被滤掉")
        check("NVDA 获多家投行上调目标价" in titles,
              "代码命中也被算进来（大小写不敏感）", str(titles))
        check(out["scanned"] == 5 and out["fresh_hits"] == 3,
              "如实上报扫描量与命中量", f"scanned={out['scanned']} hits={out['fresh_hits']}")
        check(out["terms"] == ["NVDA", "英伟达"], "词表随结果返回（便于排查空结果）",
              str(out["terms"]))
        check(all(x.get("source") for x in out["items"]), "每条都带来源")
        check(out["items"][0]["time"] >= out["items"][-1]["time"],
              "按时间倒序", f"{out['items'][0]['time']} / {out['items'][-1]['time']}")

        # 没有可用检索词时的分支
        out_f = news.sina_news("F", names=[], wire=w)
        check(out_f["ok"] is True and "检索词" in (out_f.get("error") or ""),
              "没有可用检索词时给明确原因而不是静默空", str(out_f.get("error")))
    except Exception as exc:                                   # noqa: BLE001
        check(False, "sina_news 过滤", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        news._sina_keep.clear()

    # ---------- 7. 留档 ----------
    print("\n【7】_sina_remember：留档、去重、按条目自身时刻过期")
    try:
        news._sina_keep.clear()
        now = time.time()
        news._sina_remember("NVDA", [{"docid": "d1", "ts": now - 60, "title": "A"}])
        kept = news._sina_remember("NVDA", [{"docid": "d2", "ts": now - 30, "title": "B"}])
        check(len(kept) == 2 and kept[0]["title"] == "B",
              "新条目并入留档并按时间倒序", str([k["title"] for k in kept]))

        kept = news._sina_remember("NVDA", [{"docid": "d1", "ts": now - 60, "title": "A"}])
        check(len(kept) == 2, "同一 docid 重复加入不会变成两条", f"{len(kept)} 条")

        # 关键：滚出 3 小时窗口的条目仍然在留档里（这正是留档存在的理由）
        kept = news._sina_remember("NVDA", [])
        check(len(kept) == 2, "不再命中时，留档里的条目仍然在（不会因为流滚动而消失）",
              f"{len(kept)} 条")

        # 过期分两种情况，边界就在「还在不在这一轮的流里」：
        #   掉出流了 → 按发布时刻计时，超窗就丢（否则留档会塞满旧闻）
        #   还在流里 → 不判过期（源站自己还列着它，那就不是「旧闻」）
        stale_left = {"docid": "d_gone", "ts": now - news._SINA_KEEP_SEC - 60,
                      "title": "GONE"}
        news._sina_remember("NVDA", [stale_left])
        kept = news._sina_remember("NVDA", [])
        check(all(k["title"] != "GONE" for k in kept),
              "掉出流之后，超窗条目按自己的发布时刻过期",
              str([k["title"] for k in kept]))

        # 这条是实测里真出过的问题：一篇 8.5 小时前的稿子此刻**还挂在流里**，
        # 被 6 小时窗口挡掉之后，页面就成了「命中 2 条」却只列 1 条。
        old = {"docid": "d_old", "ts": now - news._SINA_KEEP_SEC - 60, "title": "OLD"}
        kept = news._sina_remember("NVDA", [old])
        check(any(k["title"] == "OLD" for k in kept),
              "仍在本轮流里命中的条目不判过期（源站还列着它）",
              str([k["title"] for k in kept]))

        # 它一旦离开流，下一个回合就该按原时刻过期 —— 不能靠「命中过」续命
        kept = news._sina_remember("NVDA", [])
        check(all(k["title"] != "OLD" for k in kept),
              "离开流后立刻按发布时刻过期，不会因为命中过就永久续命",
              str([k["title"] for k in kept]))

        check(news._sina_keep["NVDA"], "留档是按标的分的桶")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "_sina_remember", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        news._sina_keep.clear()

    # ---------- 8. us_wire ----------
    print("\n【8】us_wire：解析与 30 秒缓存")
    orig_safe_json = news.http.safe_json
    try:
        news._wire_state.update({"at": 0.0, "items": [], "error": ""})
        calls = {"n": 0}

        def fake_json(url, **kw):
            calls["n"] += 1
            return {"result": {"data": [
                {"ctime": int(now - 100), "title": "标题<em>一</em>",
                 "docid": "x1", "media_name": "财联社", "url": "u1", "intro": "摘要一"},
                {"ctime": int(now - 50), "title": "标题二",
                 "docid": "x2", "media_name": "", "url": "u2"},
            ]}}

        news.http.safe_json = fake_json
        w1 = news.us_wire()
        check(len(w1["items"]) == 2 and w1["cached"] is False, "首次取到 2 条")
        check(w1["items"][0]["docid"] == "x2", "按时间倒序（最新在前）",
              str([i["docid"] for i in w1["items"]]))
        check(w1["items"][1]["title"] == "标题一", "标题里的 HTML 标签被清掉",
              w1["items"][1]["title"])
        check(w1["items"][1]["media"] == "财联社"
              and w1["items"][0]["media"] == "新浪财经",
              "缺 media_name 时兜底成「新浪财经」", w1["items"][0]["media"])

        w2 = news.us_wire()
        check(w2["cached"] is True and calls["n"] == 1,
              "TTL 内命中缓存，没有第二次请求", f"{calls['n']} 次")

        w3 = news.us_wire(force=True)
        check(w3["cached"] is False and calls["n"] == 2, "force=True 会重新取",
              f"{calls['n']} 次")

        # 空返回 → 带 error，且不是静默空
        news.http.safe_json = lambda url, **kw: {"result": {"data": []}}
        w4 = news.us_wire(force=True)
        check(not w4["items"] and w4["error"], "取不到时带 error 说明", w4["error"])
    except Exception as exc:                                   # noqa: BLE001
        check(False, "us_wire", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        news.http.safe_json = orig_safe_json
        news._wire_state.update({"at": 0.0, "items": [], "error": ""})

    # ---------- 9. Nasdaq 两个字段坑 ----------
    print("\n【9】_nasdaq_news：正文在 title、url 是相对路径")
    try:
        news.http.safe_json = lambda url, **kw: {"data": {"rows": [
            {"title": "Stocks settle mixed <b>as chips recover</b>",
             "url": "/articles/stocks-settle-mixed",
             "created": "Oct 16, 2026", "ago": "38 minutes ago",
             "publisher": "Reuters"},
            {"title": "Another one", "url": "https://www.nasdaq.com/already/absolute",
             "created": "Oct 15, 2026", "ago": "1 day ago", "publisher": ""},
        ]}}
        out = news._nasdaq_news("NVDA", 6)
        it = out["items"]
        check(len(it) == 2, "解出 2 条", f"{len(it)} 条")
        check(it[0]["title"] == "Stocks settle mixed as chips recover",
              "标题里的标签被清掉", it[0]["title"])
        check(it[0]["url"] == "https://www.nasdaq.com/articles/stocks-settle-mixed",
              "相对路径补上了域名（真实踩过的坑）", it[0]["url"])
        check(it[1]["url"] == "https://www.nasdaq.com/already/absolute",
              "已经是绝对地址的不要重复拼接", it[1]["url"])
        check(it[0]["ago"] == "38 minutes ago", "保留相对时间标注")
        check(it[1]["source"] == "Nasdaq", "缺 publisher 时兜底成 Nasdaq",
              it[1]["source"])

        news.http.safe_json = lambda url, **kw: None
        bad = news._nasdaq_news("NVDA", 6)
        check(bool(bad.get("error")) and not bad.get("ok"),
              "取不到时带 error 且不谎报 ok", str(bad.get("error")))
    except Exception as exc:                                   # noqa: BLE001
        check(False, "_nasdaq_news", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        news.http.safe_json = orig_safe_json

    # ---------- 10. briefing 合并 ----------
    print("\n【10】briefing：三源合并、不去重、**只给这只票的条目**")
    orig_sec, orig_ns, orig_cn = news._sec_events, news._nasdaq_news, news.quotes.cn_name
    try:
        news.drop_cache()
        news._sina_keep.clear()

        news._sec_events = lambda t, limit: {
            "source": "sec-edgar", "ok": True, "items": [
                {"time": "2026-10-01", "form": "8-K", "title": "发布经营业绩（财报）",
                 "items": ["2.02"], "url": "sec1", "source": "SEC EDGAR"},
            ]}
        news._nasdaq_news = lambda t, limit: {
            "source": "nasdaq", "ok": True, "items": [
                # 故意和 SEC 那条「同一件事、不同口径」 —— 必须两条都在
                {"time": "2026-10-02 09:00:00", "title": "发布经营业绩（财报）",
                 "source": "Reuters", "url": "ns1"},
            ]}
        news.quotes.cn_name = lambda t: "英伟达"

        w = wire(
            ("英伟达发布财报，营收超预期", now - 60, "s1", "新浪财经"),
            ("美股三大指数收涨", now - 30, "s2", "新浪财经"),
        )
        b = news.briefing("NVDA", limit=16, wire=w)

        titles = [x["title"] for x in b["items"]]
        check(titles.count("发布经营业绩（财报）") == 2,
              "同名条目**不去重**（SEC 与媒体各一条）", str(titles))
        check(all("kind" in x and "src" in x for x in b["items"]),
              "每条都标明「事件/新闻」与来源")
        check(b["counts"]["sec"] == 1 and b["counts"]["nasdaq"] == 1
              and b["counts"]["sina"] == 1,
              "counts 分源记账", str(b["counts"]))
        check(b["counts"]["scanned"] == 2 and b["counts"]["fresh_hits"] == 1,
              "counts 报出「扫了几条、命中几条」", str(b["counts"]))
        check(b["items"][0]["time"] >= b["items"][-1]["time"], "整体按时间倒序")

        # ★ 回归断言：与本标的无关的条目**一条都不许出现**。
        # 曾经这里额外返回一份「不带过滤的大盘快讯」，理由是「大盘消息也会带动股价」。
        # 实测那个流是全站滚动新闻（讣告、地方新闻、军事都在里面），挂在某只票下面
        # 只会让人以为在乱抓。删掉之后这条断言钉住「宁可空，不可脏」。
        check("美股三大指数收涨" not in [x["title"] for x in b["items"]],
              "与本标的无关的条目不出现在列表里", str(titles))
        check("wire" not in b,
              "不再返回不过滤的 wire（那一路已被实测推翻）", str(list(b)))
        check(b["names"] == ["英伟达"], "拿到了中文名并带出来", str(b["names"]))
        check(b["terms"] == ["NVDA", "英伟达"], "terms 带出来供排查", str(b["terms"]))
        check("不做摘要" in b["note"] and "不判断利好利空" in b["note"],
              "note 里保留合规口径声明")
    except Exception as exc:                                   # noqa: BLE001
        check(False, "briefing", f"抛异常了：{type(exc).__name__} {exc}")
    finally:
        news._sec_events, news._nasdaq_news = orig_sec, orig_ns
        news.quotes.cn_name = orig_cn
        news.drop_cache()
        news._sina_keep.clear()

    print("\n" + "=" * 60)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
