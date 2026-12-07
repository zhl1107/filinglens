# -*- coding: utf-8 -*-
"""探针：7x24 快讯时间流 + 新浪个股 feed 的结构，以及"按标的过滤"的可行性。

思路（如果成立，会成为新闻层的主干）：
    与其"每只票各查一次新闻"（N 只票 N 个请求），不如
    "拉一条全局快讯流，服务端按标的过滤"（固定 1 个请求，与订阅数无关）。
    这正好对上"请求数很高"这个约束。

要钉死：
    1. LivesList 每条有哪些字段？有没有时间/标题/正文/链接？
    2. 一条快讯里出现"英伟达"或"NVDA"的比例有多高？过滤后还剩多少？
    3. 拉到的最新的几条有多新？（决定轮询周期该设多少）
    4. 新浪那个 feed 的 k=NVDA 过滤是服务端做的还是客户端做的？召回准不准？
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def sess() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    return s


def get(url: str, hdr: dict | None = None) -> str:
    h = {"User-Agent": UA}
    if hdr:
        h.update(hdr)
    r = sess().get(url, headers=h, timeout=15, proxies={"http": None, "https": None})
    return r.text


def strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
    return s.strip()


def part_firehose() -> None:
    print("=" * 78)
    print("【1】东财 7x24 快讯 —— LivesList 结构 + 标的过滤可行性")
    print("-" * 78)
    txt = get("https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_1_.html",
              {"Referer": "https://kuaixun.eastmoney.com/"})
    m = re.match(r"\s*var\s+ajaxResult\s*=\s*(\{.*\})\s*;?\s*$", txt, re.S)
    if not m:
        print("  不是 var ajaxResult=... 形态，前 200 字：", txt[:200])
        return
    d = json.loads(m.group(1))
    lst = d.get("LivesList") or []
    print(f"  条数 = {len(lst)}   rc = {d.get('rc')}")
    if not lst:
        return
    print(f"  单条字段 = {sorted(lst[0].keys())}")
    print()
    ex = lst[0]
    for k, v in ex.items():
        sv = str(v)
        print(f"      {k:16s} = {sv[:110]}")
    print()

    # 时间口径
    print("  时间字段样本（前 6 条的 showtime / 相关字段）：")
    for it in lst[:6]:
        print(f"      showtime={it.get('showtime')!r:24s} title={strip_tags(it.get('title'))[:50]!r}")
    print()

    # 按标的过滤：能不能用中文名 + 代码命中
    probes = {
        "NVDA / 英伟达": [r"NVDA", r"英伟达", r"黄仁勋"],
        "AAPL / 苹果": [r"AAPL", r"苹果"],
        "TSLA / 特斯拉": [r"TSLA", r"特斯拉", r"马斯克"],
    }
    for label, pats in probes.items():
        rx = re.compile("|".join(pats), re.I)
        hits = []
        for it in lst:
            blob = strip_tags(it.get("title") or "") + " " + strip_tags(it.get("digest") or "")
            if rx.search(blob):
                hits.append(it)
        print(f"  {label:18s} 命中 {len(hits)}/{len(lst)}")
        for h in hits[:3]:
            print(f"        · {strip_tags(h.get('title'))[:70]}")
    print()


def part_sina() -> None:
    print("=" * 78)
    print("【2】新浪 feed k=NVDA —— 召回准不准？")
    print("-" * 78)
    txt = get("https://feed.mix.sina.com.cn/api/roll/get?pageid=153&lid=2516&k=NVDA&num=8&page=1",
              {"Referer": "https://finance.sina.com.cn/"})
    try:
        d = json.loads(txt)
    except Exception as e:  # noqa: BLE001
        print("  非 JSON：", txt[:200], e)
        return
    res = d.get("result") or {}
    rows = res.get("data") or []
    print(f"  total={res.get('total')}  返回 {len(rows)} 条")
    if rows:
        print(f"  单条字段 = {sorted(rows[0].keys())}")
    print()
    for r in rows[:8]:
        t = int(r.get("ctime") or r.get("mtime") or 0)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "?"
        print(f"      [{when}] {strip_tags(r.get('title'))[:64]!r}")
        print(f"                url={str(r.get('url'))[:80]}")
    print()


def main() -> None:
    part_firehose()
    part_sina()
    print("=" * 78)


if __name__ == "__main__":
    main()
