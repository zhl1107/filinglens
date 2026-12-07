# -*- coding: utf-8 -*-
"""探针：新浪美股频道流能不能当"新闻主干"。

假设：`feed.mix.sina.com.cn/api/roll/get?lid=2516` 是中文·美股·实时频道流。
      如果成立，就"一条流 + 服务端按标的过滤"，与订阅几只票无关。

要钉死三件事：
  1. 这条流一次能拉多少条？覆盖多长的时间窗？（决定轮询周期与去重窗口）
  2. 按中文名过滤的命中率如何？会不会全是"蹭词"的无关新闻？
  3. 有没有别的 lid 更贴"美股个股"（而不是宏观/大盘）？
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
HDR = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}

# 关注度高的美股，中文名按用户/搜索框里可能出现的写法列全
WATCH = {
    "NVDA": ["英伟达", "黄仁勋"],
    "AAPL": ["苹果公司", "苹果"],
    "TSLA": ["特斯拉", "马斯克"],
    "MSFT": ["微软"],
    "AMZN": ["亚马逊"],
    "GOOGL": ["谷歌", "Alphabet"],
    "META": ["Meta", "脸书"],
    "AMD": ["超微半导体", "AMD"],
    "BABA": ["阿里巴巴"],
    "PLTR": ["Palantir"],
}


def sess() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    return s


def strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    return s.replace("&nbsp;", " ").strip()


def pull(lid: int, num: int = 100) -> list[dict]:
    url = (f"https://feed.mix.sina.com.cn/api/roll/get"
           f"?pageid=153&lid={lid}&k=&num={num}&page=1")
    r = sess().get(url, headers=HDR, timeout=15, proxies={"http": None, "https": None})
    d = json.loads(r.text)
    return ((d.get("result") or {}).get("data")) or []


def part_lids() -> None:
    print("=" * 78)
    print("【1】不同 lid 的频道内容 —— 找最贴「美股个股」的那个")
    print("-" * 78)
    for lid in (2516, 2517, 2515, 2514, 2513):
        try:
            rows = pull(lid, num=6)
        except Exception as e:  # noqa: BLE001
            print(f"  lid={lid}: 失败 {type(e).__name__}: {e}"[:120])
            continue
        print(f"  lid={lid}  返回 {len(rows)} 条")
        for r in rows[:5]:
            t = int(r.get("ctime") or 0)
            when = time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "?"
            u = str(r.get("url") or "")
            cat = "usstock" if "/stock/usstock/" in u else ("china" if "/china/" in u else "other")
            print(f"      [{when}] ({cat}) {strip_tags(r.get('title'))[:56]}")
        print()


def part_filter() -> None:
    print("=" * 78)
    print("【2】lid=2516 拉 100 条，按标的过滤的命中率")
    print("-" * 78)
    rows = pull(2516, num=100)
    print(f"  拉到 {len(rows)} 条")
    if not rows:
        return

    times = [int(r.get("ctime") or 0) for r in rows if r.get("ctime")]
    if times:
        span = (max(times) - min(times)) / 60.0
        print(f"  时间窗：{time.strftime('%m-%d %H:%M', time.localtime(max(times)))} "
              f"→ {time.strftime('%m-%d %H:%M', time.localtime(min(times)))}  （跨度约 {span:.0f} 分钟）")
    print()

    total_hits = 0
    for sym, names in WATCH.items():
        rx = re.compile("|".join(re.escape(n) for n in names), re.I)
        hits = [r for r in rows if rx.search(strip_tags(r.get("title") or ""))]
        total_hits += len(hits)
        if hits:
            print(f"  {sym:6s} 命中 {len(hits)}")
            for h in hits[:4]:
                t = int(h.get("ctime") or 0)
                when = time.strftime("%H:%M", time.localtime(t)) if t else "?"
                print(f"          [{when}] {strip_tags(h.get('title'))[:66]}")
        else:
            print(f"  {sym:6s} 命中 0")
    print()
    print(f"  合计命中 {total_hits} / {len(rows)} 条")
    print("  注：命中数偏低但**不是问题** —— 过滤是「宁缺毋滥」，空手比塞无关新闻好。")
    print()


def part_dedup_key() -> None:
    print("=" * 78)
    print("【3】去重主键候选 —— 轮询时要靠它认出「这条已经推过了」")
    print("-" * 78)
    rows = pull(2516, num=5)
    if not rows:
        return
    for r in rows[:3]:
        print(f"      docid={str(r.get('docid'))[:24]!r:26s} oid={str(r.get('oid'))[:20]!r:22s} "
              f"url_tail={str(r.get('url'))[-28:]!r}")
    keys = ["docid", "oid", "url", "title"]
    for k in keys:
        vals = [r.get(k) for r in rows]
        print(f"      字段 {k:6s}: 非空 {sum(1 for v in vals if v)}/{len(vals)}  "
              f"去重后 {len(set(map(str, vals)))}")
    print()


def main() -> None:
    part_lids()
    part_filter()
    part_dedup_key()
    print("=" * 78)


if __name__ == "__main__":
    main()
