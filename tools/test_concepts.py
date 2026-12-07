# -*- coding: utf-8 -*-
"""
炒股百科内容库的硬性要求（离线）。

这些断言不是形式主义——每一条都对应一个「会把新手教错」的具体风险：

  · 必须是 A 股 / 美股**两套口径**：同一个词两地规则常常相反。
    最典型是「涨跌停」：A 股有明确限制，美股没有（只有 LULD 熔断）。
    混成一段写，新手看完会以为美股也有 10% 限制。
  · 必须有**带数字的例子**：没有数字的概念等于没讲。
  · 必须有**常见误区**：新手踩的坑比定义更值得写。
  · id 必须是纯 ASCII：它要进 URL / 锚点 / ``data-`` 属性。
    （曾经手滑写进一个西里尔字母的 id，肉眼完全看不出来。）
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import concepts     # noqa: E402

PASS = FAIL = 0


def check(ok: bool, label: str, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}" + (f"  ← {extra}" if extra else ""))


def section(t: str) -> None:
    print(f"\n【{t}】")


CATS = [k for k, _ in concepts.CATEGORIES]
ITEMS = concepts.CONCEPTS

try:
    section("1. 结构与字段完整性")
    required = ("id", "category", "title", "en", "one_liner", "cn", "us", "example", "pitfalls")
    missing = [((c.get("id") or "?"), [k for k in required if not c.get(k)]) for c in ITEMS]
    bad = [m for m in missing if m[1]]
    check(not bad, f"每条都具备 {len(required)} 个必填字段", str(bad[:3]))
    check(len(ITEMS) >= 25, f"概念数量够用（{len(ITEMS)} 条）", len(ITEMS))

    section("2. id 必须纯 ASCII 且唯一（要进 URL / data- 属性）")
    ids = [c["id"] for c in ITEMS]
    non_ascii = [i for i in ids if not i.isascii()]
    check(not non_ascii, "id 全为 ASCII（防止肉眼不可见的西里尔字母混入）", str(non_ascii))
    dup = {i for i in ids if ids.count(i) > 1}
    check(not dup, "id 无重复", str(dup))
    check(all(i and " " not in i for i in ids), "id 不含空格", str([i for i in ids if " " in i]))

    section("3. 中美口径必须分开写，且不能是同一段话")
    same = []
    for c in ITEMS:
        cn, us = str(c["cn"]).strip(), str(c["us"]).strip()
        if cn == us or (len(cn) > 12 and cn in us) or (len(us) > 12 and us in cn):
            same.append(c["id"])
    check(not same, "没有「A 股和美股写成同一句」的概念", str(same))
    short = [c["id"] for c in ITEMS if len(str(c["cn"])) < 8 or len(str(c["us"])) < 8]
    check(not short, "两边都写足了（各 ≥8 字）", str(short))

    section("4. 例子必须带数字")
    no_num = [c["id"] for c in ITEMS
              if not any(ch.isdigit() for ch in str(c["example"]))]
    check(not no_num, "每个例子里都有具体数字", str(no_num))
    too_short = [c["id"] for c in ITEMS if len(str(c["example"])) < 30]
    check(not too_short, "例子不是一句话敷衍（≥30 字）", str(too_short))

    section("5. 常见误区")
    empty_pit = [c["id"] for c in ITEMS if not c.get("pitfalls")]
    check(not empty_pit, "每条都有常见误区", str(empty_pit))
    check(all(len(c["pitfalls"]) >= 1 for c in ITEMS), "至少 1 条")
    multi = sum(1 for c in ITEMS if len(c["pitfalls"]) >= 2)
    check(multi >= len(ITEMS) * 0.6, f"多数概念给了 2 条以上误区（{multi}/{len(ITEMS)}）", multi)

    section("6. 分类覆盖：五类都要有货")
    for key, label in concepts.CATEGORIES:
        n = sum(1 for c in ITEMS if c["category"] == key)
        check(n >= 2, f"{label}（{key}）：{n} 条", n)
    unknown = [c["id"] for c in ITEMS if c["category"] not in CATS]
    check(not unknown, "没有分类写错的概念", str(unknown))

    section("7. 动画规格必须是前端认识的 kind")
    known = {"candle", "volume", "ma", "limit", "halt", "leverage", "t0", "option",
             "table", "pe", "futures", "color", "order", "auction", "extended",
             "pb", "roe", "margin", "fcf", "goodwill", "dilution"}
    bad_kind = [(c["id"], (c.get("anim") or {}).get("kind"))
                for c in ITEMS
                if (c.get("anim") or {}).get("kind") and (c["anim"]["kind"] not in known)]
    check(not bad_kind, "anim.kind 都在允许集合里", str(bad_kind))

    # 曾经有过一个很尴尬的错：商誉、摊薄、PB、ROE 全都指向 PE 的演示，
    # 于是六个不同概念底下挂着同一张「股价 100 ÷ 每股赚 5 = 20 年回本」。
    # 现在每个概念必须有自己的图（或干脆不配，别借用别人的）。
    share_pe = [c["id"] for c in ITEMS
                if (c.get("anim") or {}).get("kind") == "pe" and c["id"] != "pe"]
    check(not share_pe, "没有别的概念借用市盈率的演示图", str(share_pe))
    # 概念 id 和动画 kind 不是一回事：毛利率的 id 是 `gross-margin`、动画叫 `margin`；
    # 而 `margin` 这个 id 是「杠杆」（用 leverage 图）。所以按 id → kind 显式对照。
    for cid, kind in (("pb", "pb"), ("roe", "roe"), ("gross-margin", "margin"),
                      ("fcf", "fcf"), ("goodwill", "goodwill"), ("dilution", "dilution")):
        c = next((x for x in ITEMS if x["id"] == cid), None)
        check(c is not None and (c.get("anim") or {}).get("kind") == kind,
              f"{cid} 用自己的演示图（{kind}）", str((c or {}).get("anim")))

    section("8. 用户点名的概念一个都不能少")
    need = {
        "涨跌停": "limit", "熔断": "circuit", "杠杆": "margin", "期货": "futures",
        "期权": "options", "做 T": None, "K 线": "candle", "市盈率": "pe",
    }
    titles = " ".join(c["title"] for c in ITEMS)
    for kw in need:
        check(kw in titles, f"包含「{kw}」")
    check(any(c["id"] == "zuot" for c in ITEMS), "做 T 用 ASCII id（zuot）")
    # 「做T」中间有没有空格都该能搜到
    check(any(c["id"] == "zuot" for c in concepts.search("做T")),
          "不带空格的「做T」也能搜到", str([c["id"] for c in concepts.search("做T")][:3]))

    section("9. 搜索")
    check([c["id"] for c in concepts.search("熔断")][:1] == ["circuit"],
          "搜「熔断」→ 熔断", str([c["id"] for c in concepts.search("熔断")][:3]))
    check([c["id"] for c in concepts.search("期权")][:1] == ["options"],
          "搜「期权」→ 期权", str([c["id"] for c in concepts.search("期权")][:3]))
    check(len(concepts.search("")) == len(ITEMS), "空查询返回全部")
    check(concepts.search("zzzz不存在zzz") == [], "查不到返回空列表")
    # 英文名也要能搜（看美股新闻时用得上）
    check(any(c["id"] == "options" for c in concepts.search("option")),
          "英文 option 能搜到期权", str([c["id"] for c in concepts.search("option")][:3]))

    section("10. 分组顺序与统计")
    g = concepts.grouped()
    check([x["key"] for x in g] == [k for k, _ in concepts.CATEGORIES if k in
                                    {c["category"] for c in ITEMS}],
          "分组按 CATEGORIES 的顺序", str([x["key"] for x in g]))
    check(sum(len(x["items"]) for x in g) == len(ITEMS), "分组总数等于概念总数")
    st = concepts.stats()
    check(st["total"] == len(ITEMS), "stats.total 正确", st["total"])
    check(concepts.get("limit-up") is not None, "get() 能按 id 取到")
    check(concepts.get("nope") is None, "get() 找不到返回 None")

finally:
    pass

print("\n" + "=" * 60)
print(f" 结论：{PASS} 通过 / {FAIL} 失败")
print("=" * 60)
sys.exit(1 if FAIL else 0)
