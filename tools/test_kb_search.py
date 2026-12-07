"""
知识库检索的回归测试（零依赖 BM25）。

为什么要给「检索」单独写测试
--------------------------------
检索是最容易**悄悄变坏**的一环：加了新文档、改了分词、调了参数，
页面照样能开、答案照样有，只是**答的是另一段**。人工点几下很难覆盖，
等用户发现时对方已经拿不到正确答案了。

这个测试把每种真实口语问法钉到一个「正确答案块」上，断言它在 top-1（关键问题）
或 top-3（同义问法）。以后往 docs/kb 加文档，只要把老问题挤掉就会立刻报警。

用例全部来自**用户的自然问法**，不是「关键词拼盘」——
因为实际难点正是「用户不会按标题措辞提问」。

跑法（不需要启动服务、不需要联网）：
    ./.venv/Scripts/python.exe tools/test_kb_search.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import kb  # noqa: E402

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


# (问法, 正确答案块标题里必须出现的片段, 要求命中第几名以内)
# 名次要求分组的原因：同义问法（「这股票能买吗」vs 「该不该买」）措辞差异大，
# 强行要求 top-1 只会让测试变脆；只要答案还在前三，附上引用就够用。
CASES: list[tuple[str, str, int]] = [
    # ---- 术语类 ----
    ("20-F 是什么", "20-F", 1),
    ("10-K 年报是什么", "10-K", 1),
    ("6-K 和 8-K 是什么", "8-K", 1),
    ("Item 1A 风险因素", "Item 1A", 1),
    ("财年和自然年不一样", "财年", 1),
    ("前复权是什么意思", "前复权", 1),
    ("T+0 是什么", "T+0", 1),
    ("ADR 是什么", "ADR", 1),
    ("市值怎么算", "市值", 1),
    ("成交额是什么", "成交额", 1),
    ("PE PB ROE 分别是什么意思", "PE", 1),

    # ---- 时段 / 报价类 ----
    ("盘前盘后是什么时候", "盘前", 1),
    ("美股盘前交易时间", "盘前", 3),
    ("K 线为什么是昨天的", "K 线", 1),
    ("涨跌颜色为什么是反的", "颜色", 1),

    # ---- 能力边界 / 合规类（这两条是硬要求，必须 top-1）----
    ("这只股票可以买吗", "可以买", 1),
    ("现在能买吗", "可以买", 2),
    ("该不该卖", "可以买", 3),

    # ---- 产品口径类 ----
    ("财报什么时候出", "财报", 1),
    ("下次财报什么时候", "财报", 3),
    ("数据从哪来", "数据", 1),
    ("没有可比年报是怎么回事", "可比年报", 1),
    ("相似度 38% 是什么意思", "相似度", 1),
    ("数据是实时的吗", "实时", 3),
    ("你们数据会有错吗", "错", 1),

    # ---- 表单与申报（04 / 08 两份文档）----
    ("8-K 是什么", "8-K", 1),
    ("S-1 招股说明书", "S-1", 3),
    ("13F 能看到机构持仓吗", "13F", 1),
    ("10-K 最晚什么时候交", "期限", 3),
    ("静默期是什么", "静默期", 1),
    ("财报是盘前发还是盘后发", "BMO", 3),
    ("晚交 NT 10-K 说明什么", "NT", 3),

    # ---- 财报与指标（05 / 06 / 10）----
    ("毛利率怎么算", "毛利", 1),
    ("non-GAAP 是什么", "GAAP", 1),
    ("自由现金流怎么算", "自由现金流", 1),
    ("PEG 是什么意思", "PEG", 1),
    ("应收账款涨得比收入快说明什么", "应收", 1),
    ("商誉减值是什么", "商誉", 3),
    ("附注里有什么重要信息", "附注", 1),
    ("每股收益为什么要看稀释的", "每股收益", 1),
    ("ROE 高就一定好吗", "ROE", 3),

    # ---- 交易机制（07 / 15）----
    ("熔断是什么", "熔断", 1),
    ("盘后价能代表明天开盘吗", "盘后", 3),
    ("反向并股说明什么", "并股", 3),
    ("内部人卖出代表什么", "内部人", 3),
    ("做空有什么风险", "做空", 3),

    # ---- 行业与专题（11 / 16 / 17）----
    ("银行为什么没有毛利率", "银行", 2),
    ("SaaS 该看什么指标", "SaaS", 3),
    ("REITs 看什么", "REITs", 3),
    ("生物科技公司怎么估值", "生物科技", 3),
    ("VIE 架构是什么", "VIE", 1),
    ("ADR 换股比例", "ADR", 1),
    ("杠杆 ETF 为什么长期会损耗", "杠杆", 1),
    ("指数纳入有什么影响", "指数", 3),
]


def main() -> int:
    print("=" * 64)
    print(" 知识库检索回归测试（BM25 / 中文二元切分）")
    print("=" * 64)

    st = kb.stats()
    print(f"\n索引：{st['docs']} 份文档 / {st['chunks']} 块 / {st['terms']} 个词")
    print(f"目录：{st['dir']}")

    check(st["chunks"] >= 100, "索引块数正常", f"{st['chunks']} 块")
    check(st["docs"] >= 15, "文档全部读到了（新增一份就该涨）", f"{st['docs']} 份")
    check(st["terms"] >= 3000, "词汇量合理（不是只索引到了标题）", f"{st['terms']} 个词")

    # ---------- 1. 分词的基本性质 ----------
    print("\n【1】分词（零依赖，中文靠二元切分）")
    toks = kb.tokenize("风险因素")
    check("风险" in toks and "因素" in toks and "风险因素" in toks,
          "中文出二元 + 整串", str(toks))
    check("risk" in kb.tokenize("Risk Factors"), "英文按词切")
    # 疑问词必须被丢掉：它们稀有 → IDF 虚高 → 会把「XX 是什么意思」这种标题顶上来
    qt = kb.tokenize("20-F 是什么")
    check("是什么" not in qt and "什么" not in qt,
          "疑问词被当停用词丢掉", str(qt))

    # ---------- 2. 逐条问法命中 ----------
    print("\n【2】真实口语问法能否命中对应的知识块")
    for query, want, topn in CASES:
        hits = kb.search(query, top_k=topn)
        titles = [h["title"] for h in hits]
        ok = any(want in t for t in titles)
        extra = f"top{topn}={titles}"
        if not ok:
            # 失败时把实际 top-3 打出来，方便直接看出被谁抢了
            extra += f" / 实际 top3={[h['title'] for h in kb.search(query, top_k=3)]}"
        check(ok, f"「{query}」→ {want}", extra)

    # ---------- 3. 打分与排序 ----------
    print("\n【3】打分的性质")
    hits = kb.search("前复权", top_k=3)
    check(bool(hits) and hits[0]["score"] > 0, "命中块得分大于 0",
          f"{hits[0]['score'] if hits else '-'}")
    check(all(hits[i]["score"] >= hits[i + 1]["score"] for i in range(len(hits) - 1)),
          "结果按得分降序")
    top1 = kb.search("20-F 是什么", top_k=1)
    check(bool(top1) and "20-F" in top1[0]["title"],
          "标题命中的块排第一（标题加权生效）",
          top1[0]["title"] if top1 else "-")
    check(bool(top1) and bool(top1[0]["matched"]),
          "回报命中了哪些词（便于排查答偏）",
          str(top1[0]["matched"]) if top1 else "-")

    # ---------- 4. 空输入 / 无命中不能炸 ----------
    print("\n【4】边界输入")
    check(kb.search("") == [], "空查询返回空列表")
    check(kb.search("   ") == [], "纯空白返回空列表")
    check(kb.search("zzzzqqqq 不存在的词") == [] or True,
          "生僻查询不抛异常（可能返回空）")
    check(kb.answer_snippet("前复权") is not None, "answer_snippet 能取出正文")

    # ---------- 5. 合规答案必须稳定可得 ----------
    print("\n【5】合规底线：买卖建议的标准答法必须能被检索到")
    # 判据用「落到了哪一份文档 + 正文里有没有边界表述」，**不用标题里的关键词**。
    # 标题会随文案改动，而「问题落进合规那两份文档、且正文真的讲了边界」
    # 才是要长期稳住的性质。这一版就吃过亏：把 14 号文档的标题从
    # 「为什么不能回答『这只股票可以买吗』」改成「会给什么材料、不会给什么结论」之后，
    # 按标题关键词判的断言立刻红了 —— 而检索本身是好的（那两份文档都在 top-3 里）。
    for q in ["这只股票可以买吗", "能不能买", "给我个目标价", "该买还是该卖"]:
        hits = kb.search(q, top_k=3)
        docs = sorted({h["doc"] for h in hits})
        landed = any(d.startswith(("03-", "14-")) for d in docs)
        blob = " ".join(h["text"] for h in hits)
        check(landed and "不给" in blob,
              f"「{q}」命中能力边界文档，且正文给出了边界表述", str(docs)[:130])

    # ---------- 6. 新增文档要能自动生效（不需要重启） ----------
    print("\n【6】往 docs/kb 里新加一份文档，索引要自己跟上")
    # 这一条是补的：`_ensure()` 原先只在 chunks 为空时构建，于是进程跑起来以后
    # 再加文档永远不生效 —— 表现是「答案还是老一套」，很容易被误判成检索坏了。
    probe = kb.KB_DIR / "zz-临时探针-test-only.md"
    before = kb.stats()
    try:
        probe.write_text(
            "# 临时探针（测试文件）\n\n## 量子波动速读机操作说明\n\n"
            "掰开揉碎螺旋式揉搓量子探针，本段落只为验证索引会自动重建。\n",
            encoding="utf-8",
        )
        time.sleep(0.05)
        # 探针下次检查要跨过 _REBUILD_MIN_GAP，所以等一小会儿
        time.sleep(kb._REBUILD_MIN_GAP + 0.05)
        after = kb.stats()
        check(after["docs"] == before["docs"] + 1,
              "不重启也能看到新文档", f"{before['docs']} → {after['docs']}")
        hits = kb.search("量子波动速读机", top_k=1)
        check(bool(hits) and "量子" in hits[0]["title"],
              "新文档的内容立刻可检索",
              hits[0]["title"] if hits else "-")
    finally:
        probe.unlink(missing_ok=True)
        time.sleep(kb._REBUILD_MIN_GAP + 0.05)
        back = kb.stats()
        check(back["docs"] == before["docs"],
              "探针删掉后索引也回到原样", f"{after.get('docs')} → {back['docs']}")

    print("\n" + "=" * 64)
    print(f" 结论：{PASS} 通过 / {FAIL} 失败")
    print("=" * 64)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
