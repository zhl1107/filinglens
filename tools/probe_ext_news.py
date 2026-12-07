# -*- coding: utf-8 -*-
"""探针：腾讯的延长时段（盘前/盘后）+ 更好的新闻源候选。

要解决两件事：
  A. 新浪报价有盘前/盘后（[21..27] 块），腾讯 qt.gtimg.cn 的 73 个字段里有没有？
     —— 有的话腾讯可以做完整备份；没有的话延期时段仍然只能靠新浪。
  B. 东财全站搜索（search-api-web）召回太差（搜"英伟达"回来的是 A 股回购、
     上海经济、胖东来）。找按"标的"定位的新闻接口，而不是按关键词。

每个候选都只打一次，看返回结构里有没有"这只票"的味道。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def sess() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    return s


def hit(label: str, url: str, headers: dict | None = None, enc: str | None = None,
        show: int = 320) -> None:
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    try:
        r = sess().get(url, headers=h, timeout=12, proxies={"http": None, "https": None})
        if enc:
            r.encoding = enc
        txt = r.text
        print(f"  OK  {label}")
        print(f"      status={r.status_code} bytes={len(r.content)}")
        print(f"      {txt[:show]}".replace("\n", " "))
    except Exception as e:  # noqa: BLE001
        print(f"  XX  {label}")
        print(f"      {type(e).__name__}: {e}"[:200])
    print()


def part_a_tencent_ext() -> None:
    print("=" * 78)
    print("【A】腾讯有没有美股盘前/盘后？")
    print("-" * 78)
    cands = [
        ("qt 单只（看 [67] 那个可疑字段是否是盘后价）", "https://qt.gtimg.cn/q=usNVDA", {"Referer": "https://gu.qq.com/"}, "gbk"),
        ("qt 双市场码（.OQ / 无后缀）", "https://qt.gtimg.cn/q=usNVDA.OQ,usAAPL.OQ", {"Referer": "https://gu.qq.com/"}, "gbk"),
        ("qt 加 _pm 后缀（腾讯常见延长时段约定）", "https://qt.gtimg.cn/q=usNVDA_pm", {"Referer": "https://gu.qq.com/"}, "gbk"),
        ("usMinute 响应里的 pandata 段", "https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=usNVDA", None, None),
    ]
    for label, url, hdr, enc in cands:
        hit(label, url, hdr, enc)


def part_b_news() -> None:
    print("=" * 78)
    print("【B】新闻源候选 —— 要「按标的定位」而不是「全站关键词搜索」")
    print("-" * 78)

    # B1 腾讯个股新闻搜索（按 symbol）
    hit("腾讯 proxy.finance.qq.com 个股资讯 search",
        "https://proxy.finance.qq.com/ifzqgtimg/appstock/news/info/search"
        "?symbol=usNVDA&n=5&p=1&_var=",
        {"Referer": "https://gu.qq.com/"})

    # B2 东财"个股新闻"列表接口（按 secid，不是全站搜索）
    hit("东财 个股新闻列表 getNewsByColumns",
        "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
        "?client=web&biz=web_news_col&column=1&order=1&needInteractData=0"
        "&page_index=1&page_size=5&req_trace=1&fields=code,showTime,title,mediaName,summary,url"
        "&types=1&code=105.NVDA",
        {"Referer": "https://quote.eastmoney.com/"})

    # B3 东财 7x24 全球财经快讯（不经关键词，纯时间流）
    hit("东财 7x24 快讯 getlist",
        "https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_1_.html",
        {"Referer": "https://kuaixun.eastmoney.com/"})

    # B4 东财全站搜索（现役，做对照）
    param = {
        "uid": "", "keyword": "NVDA",
        "type": ["cmsArticleWebOld"], "client": "web", "clientType": "web",
        "clientVersion": "curr",
        "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "time",
                                       "pageIndex": 1, "pageSize": 3}},
    }
    hit("东财 全站搜索（现役，召回差）",
        "https://search-api-web.eastmoney.com/search/jsonp?cb=cb&param="
        + urllib.parse.quote(json.dumps(param, ensure_ascii=False)),
        {"Referer": "https://so.eastmoney.com/"})

    # B5 新浪财经个股新闻（按 symbol）
    hit("新浪 个股新闻 feed",
        "https://feed.mix.sina.com.cn/api/roll/get"
        "?pageid=153&lid=2516&k=NVDA&num=5&page=1",
        {"Referer": "https://finance.sina.com.cn/"})

    # B6 SEC EDGAR 全文检索（官方，按 CIK）
    hit("SEC EDGAR full-text search（官方，按 CIK）",
        "https://efts.sec.gov/LATEST/search-index?q=%22NVDA%22",
        {"User-Agent": "FilingLens research contact@example.com"})


def main() -> None:
    part_a_tencent_ext()
    part_b_news()
    print("=" * 78)


if __name__ == "__main__":
    main()
