# -*- coding: utf-8 -*-
"""
构建差异检测内核的**人工标注评估集**（MVP-8 的第一半）。

为什么需要这个
--------------
内核靠两个人工阈值（`RELATED_THRESHOLD=0.34` / `UNCHANGED_THRESHOLD=0.82`）
把句子对分成「无关 / 改动 / 未变」。这两个数字是怎么定的？如果只凭调参时
看着顺眼，那「差异检测准不准」就永远没有答案 —— 而它恰好是整个项目的内核。
所以要把「准不准」变成一个**可复现的数字**：抽样 → 人工判定 → 算精确率。

抽样怎么抽（这一步的方法决定结论可不可信）
------------------------------------------
1. **按类别分层**：`modified` / `added` / `removed` / `unchanged` 各自独立抽，
   因为四类错误的后果完全不同（把没变的判成变了 = 噪声；
   把变了的判成没变 = **漏报**，代价最大）。
2. **均匀层 + 边界层**：均匀层给「这套参数在真实数据上的总体表现」；
   边界层专门抽**贴着阈值**的样本（`modified` 里相似度 0.34~0.42、
   `unchanged` 里 0.82~0.90），因为错判一定集中在边界上。
   两层分开统计 —— 混在一起会互相污染，均匀层被边界层拉低、边界层被均匀层稀释。
3. **给 added / removed 附上「另一期最像的 3 句」**：判断一条「新增」是不是真的新增，
   光看它本身没法判断，必须看另一期有没有近似句（有 → 其实是改写的漏配）。

产物
----
`tools/eval/samples.json`  —— 待标注的样本（含判定所需的上下文）
`tools/eval/README.md`      —— 这套评估的说明（由本脚本刷新）

跑法：
    ./.venv/Scripts/python.exe tools/eval_build.py
    ./.venv/Scripts/python.exe tools/eval_build.py --per-kind 2 --seed 7
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import filing_diff as fd  # noqa: E402

SECTIONS = ROOT / "data" / "sections"
OUT_DIR = ROOT / "tools" / "eval"

# 边界带：贴着阈值的相似度区间。错判几乎都长在这里。
BOUNDARY_MODIFIED = (fd.RELATED_THRESHOLD, fd.RELATED_THRESHOLD + 0.08)
BOUNDARY_UNCHANGED = (fd.UNCHANGED_THRESHOLD, fd.UNCHANGED_THRESHOLD + 0.08)

_NAME = re.compile(r"^([A-Za-z.\-]+)_([0-9\-]+)_(.+)\.txt$")


def list_pairs() -> list[dict]:
    """
    找出「同一只票 + 同一章节 + 两期」的文件对。

    文件名形如 `NVDA_0001045810-25-000023_risk_factors.txt`。
    期次按 accession 里的年份段排（`-25-` < `-26-`），不能按文件名排序 ——
    `0001628280-25-...` 和 `0001045810-26-...` 按字符串排会把年新的排到前面。
    """
    buckets: dict[tuple[str, str], list[tuple[str, str, Path]]] = defaultdict(list)
    for p in sorted(SECTIONS.glob("*.txt")):
        m = _NAME.match(p.name)
        if not m:
            continue
        ticker, acc, section = m.group(1), m.group(2), m.group(3)
        year = acc.split("-")[1] if "-" in acc else "00"
        buckets[(ticker.upper(), section)].append((year + acc, acc, p))

    pairs, skipped = [], []
    for (ticker, section), items in sorted(buckets.items()):
        if len(items) < 2:
            continue
        items.sort(key=lambda x: x[0])
        old, new = items[0], items[-1]
        # 0 字节的空文件是早前中断的拉取残留。用它去抽样只会得到 0 条样本，
        # 更容易被误读成「这家公司没有差异」—— 所以显式跳过并说出来。
        empty = [p[2].name for p in (old, new) if p[2].stat().st_size == 0]
        if empty:
            skipped.append((f"{ticker} {section}", empty))
            continue
        pairs.append({
            "ticker": ticker, "section": section,
            "old_acc": old[1], "new_acc": new[1],
            "old_path": old[2], "new_path": new[2],
            "label": f"{ticker} {old[1]} → {new[1]}（{section}）",
        })
    if skipped:
        print("⚠ 跳过（章节缓存是 0 字节，需要重新拉取）：")
        for name, files in skipped:
            print(f"    {name} → {', '.join(files)}")
    return pairs


def _best_other(text: str, other_norm: list[str], other_sents: list[str], k: int = 3) -> list[dict]:
    """给一条「新增/删除」找另一期最像的几句，标注者据此判断是否真没有对应物。"""
    t = fd.normalize(text)
    scored = sorted((fd.similarity(t, o), i) for i, o in enumerate(other_norm))[-k:]
    scored.reverse()
    return [{"similarity": round(s, 4), "text": fd.preview(other_sents[i], 260)}
            for s, i in scored if s > 0]


def sample_pair(pair: dict, per_kind: int, per_boundary: int, rng: random.Random) -> list[dict]:
    """对一组年报对，按类别分层抽样。"""
    old_text = pair["old_path"].read_text(encoding="utf-8", errors="replace")
    new_text = pair["new_path"].read_text(encoding="utf-8", errors="replace")
    old_s = fd.split_sentences(old_text)
    new_s = fd.split_sentences(new_text)
    if not old_s or not new_s:
        return []

    old_n = [fd.normalize(s) for s in old_s]
    new_n = [fd.normalize(s) for s in new_s]
    matched = fd.match_sentences(old_n, new_n)

    # 复现 align() 的内部分类，为的是拿到 unchanged 的成对样本
    modified, unchanged = [], []
    for score, i, j in matched:
        rec = {
            "similarity": round(score, 4),
            "old": fd.preview(old_s[i], 420),
            "new": fd.preview(new_s[j], 420),
        }
        (unchanged if score >= fd.UNCHANGED_THRESHOLD else modified).append(rec)

    matched_old = {i for _, i, _ in matched}
    matched_new = {j for _, _, j in matched}
    added = [fd.preview(new_s[j], 420) for j in range(len(new_s)) if j not in matched_new]
    removed = [fd.preview(old_s[i], 420) for i in range(len(old_s)) if i not in matched_old]

    out: list[dict] = []
    # 同一家公司可能有多组年报对（不同章节共用同一对 accession，比如 EVO 的
    # management_discussion 与 risk_factors），所以 id 必须带上 section，
    # 否则不同章节的样本会撞成同一个 id —— 标注会被静默覆盖，且总数对不上。
    # 同理 n 是在每组 pair 内重新计数的，跨 pair 也不唯一。
    id_prefix = f"{pair['ticker']}/{pair['new_acc'][-6:]}/{pair['section']}"

    def add(kind, stratum, rec, sim=None, ctx=None):
        out.append({
            "id": f"{id_prefix}/{kind}/{len(out) + 1:03d}",
            "ticker": pair["ticker"],
            "section": pair["section"],
            "pair": f"{pair['old_acc'][-6:]}→{pair['new_acc'][-6:]}",
            "kind": kind,
            "stratum": stratum,
            "similarity": sim,
            **rec,
            **({"context": ctx} if ctx else {}),
        })

    def pick(pool, n):
        if len(pool) <= n:
            return list(pool)
        return rng.sample(pool, n)

    for rec in pick(modified, per_kind):
        add("modified", "uniform", {"old": rec["old"], "new": rec["new"]}, rec["similarity"])

    boundary_mod = [r for r in modified
                    if BOUNDARY_MODIFIED[0] <= r["similarity"] <= BOUNDARY_MODIFIED[1]]
    for rec in pick(boundary_mod, per_boundary):
        add("modified", "boundary", {"old": rec["old"], "new": rec["new"]}, rec["similarity"])

    for rec in pick(unchanged, per_kind):
        add("unchanged", "uniform", {"old": rec["old"], "new": rec["new"]}, rec["similarity"])

    boundary_unch = [r for r in unchanged
                     if BOUNDARY_UNCHANGED[0] <= r["similarity"] <= BOUNDARY_UNCHANGED[1]]
    for rec in pick(boundary_unch, per_boundary):
        add("unchanged", "boundary", {"old": rec["old"], "new": rec["new"]}, rec["similarity"])

    for text in pick(added, per_kind):
        add("added", "uniform", {"new": text}, ctx=_best_other(text, old_n, old_s))
    for text in pick(removed, per_kind):
        add("removed", "uniform", {"old": text}, ctx=_best_other(text, new_n, new_s))

    return out


def write_readme(samples: list[dict], pairs: list[dict]) -> None:
    by_kind = defaultdict(int)
    by_stratum = defaultdict(int)
    for s in samples:
        by_kind[s["kind"]] += 1
        by_stratum[s["stratum"]] += 1
    rows = "\n".join(
        f"| {p['ticker']} | {p['section']} | {p['old_acc']} → {p['new_acc']} |" for p in pairs
    )
    (OUT_DIR / "README.md").write_text(f"""# 差异检测内核的评估集

内核用两个人工阈值把句子对分成「无关 / 改动 / 未变」。**这两个数字准不准，
决定了整个项目准不准**，所以要有可复现的度量，而不是「看着还行」。

## 这套评估怎么做的

1. **抽样来源**：`data/sections/` 里缓存的真实年报章节 —— 共 **{len(pairs)} 组**
   同一只票、同一章节、相邻两期的文件对（10-K 的 Item 1A，20-F 的 Item 3/4/5）。
2. **分层抽样**（{len(samples)} 条）：
   | 类别 | 条数 | 判定问题 |
   |---|---|---|
   | `modified` | {by_kind['modified']} | 这两句真的是「同一句被改写」吗？ |
   | `unchanged` | {by_kind['unchanged']} | 这两句真的实质未变吗？ |
   | `added` | {by_kind['added']} | 这条真的在上一期找不到对应内容吗？ |
   | `removed` | {by_kind['removed']} | 这条真的在这一期被删掉了吗？ |

   其中 **{by_stratum['boundary']} 条来自「边界层」**（贴着阈值：`modified` 相似度
   0.34~0.42、`unchanged` 0.82~0.90）。错判一定集中在边界上，所以边界层单独统计 ——
   和均匀层混在一起会互相污染。
3. **`added` / `removed` 附「另一期最像的 3 句」**：判断「是否真新增」不可能只看它本身，
   必须看另一期有没有近似句。有高分近似句 → 其实是改写的漏配，不是新增。

## 参与评估的 {len(pairs)} 组年报对

| 代码 | 章节 | 期次 |
|---|---|---|
{rows}

## 怎么跑

```bash
# 1. 抽样（改了数据或阈值后重跑；默认固定随机种子，结果可复现）
./.venv/Scripts/python.exe tools/eval_build.py

# 2. 标注（交互式，y=判对了 / n=判错了 / u=说不准 / s=跳过）
./.venv/Scripts/python.exe tools/label_diff.py

# 3. 算指标（--write 会把结果写成 RESULTS.md，数字现场算，不手抄）
./.venv/Scripts/python.exe tools/eval_metrics.py
./.venv/Scripts/python.exe tools/eval_metrics.py --write
```

标注结果落在 `labels.json`，**和 `samples.json` 分开放** ——
重跑抽样不会冲掉已经标好的结果（按 `id` 对齐）。**指标结果在 `RESULTS.md`**，
由 `eval_metrics.py --write` 生成。

> **`id` 必须唯一，这是硬约束。** id 里带 `section` 不是因为好看 ——
> EVO 的 `management_discussion` 和 `risk_factors` 共用同一对 accession，
> 少了 section 两个章节的样本会撞成同一个 id，导入时后一条静默覆盖前一条。
> 曾经因此 66 条只剩 60 条，而被吃掉的恰好是判错样本，指标被悄悄抬高。
> `eval_build.py` 写盘前和 `label_diff.py` 读盘时都会检查重复，撞了就报错退出。

## 说清局限

- **这是抽样估计，不是全量标注**。每条都带 Wilson 95% 置信区间，
  样本量小的时候区间会很宽，别把「{len(samples)} 条里错了 2 条」直接读成 96.7%。
- **样本是相邻两期年报**，同一家公司前后两年。没有覆盖「跨三年以上」「并购导致章节重组」
  这类更极端的情况。
- **标注者是谁要写清楚**（`labels.json` 里的 `labeled_by` 字段）。
  如果是模型辅助标注、还没有人工复核，指标只能当**上界参考**，不能当验收标准。
""", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-kind", type=int, default=1, help="每个类别每组抽几条（均匀层）")
    ap.add_argument("--per-boundary", type=int, default=1, help="每组抽几条边界层样本")
    ap.add_argument("--seed", type=int, default=20261017)
    args = ap.parse_args()

    pairs = list_pairs()
    if not pairs:
        print("❌ data/sections/ 里没有找到「同一只票同一章节两期」的文件对")
        return 1

    rng = random.Random(args.seed)
    samples: list[dict] = []
    for p in pairs:
        got = sample_pair(p, args.per_kind, args.per_boundary, rng)
        print(f"  {p['label']}  →  {len(got)} 条")
        samples.extend(got)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # 硬校验：id 必须唯一。曾经因为 id 里没带 section，EVO 两个章节的样本撞成
    # 同一个 id，导入后 66 条只剩 60 条，而且被覆盖的那条恰好是判错样本 ——
    # 指标会被悄悄抬高。这类「静默改数据」的错误必须在写盘前拦住。
    dup = [k for k, v in Counter(s["id"] for s in samples).items() if v > 1]
    if dup:
        print(f"❌ 样本 id 重复（{len(dup)} 组），会导致标注互相覆盖：")
        for k in dup[:5]:
            print(f"     {k}")
        return 1

    (OUT_DIR / "samples.json").write_text(
        json.dumps({
            "built_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
            "seed": args.seed,
            "thresholds": {
                "RELATED": fd.RELATED_THRESHOLD,
                "UNCHANGED": fd.UNCHANGED_THRESHOLD,
                "MIN_SENT_LEN": fd.MIN_SENT_LEN,
            },
            "pairs": [{"ticker": p["ticker"], "section": p["section"],
                       "old_acc": p["old_acc"], "new_acc": p["new_acc"]} for p in pairs],
            "samples": samples,
        }, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    write_readme(samples, pairs)

    by_kind = defaultdict(int)
    for s in samples:
        by_kind[s["kind"]] += 1
    print(f"\n共 {len(samples)} 条：" + " / ".join(f"{k} {v}" for k, v in sorted(by_kind.items())))
    print(f"写到 tools/eval/samples.json，说明写到 tools/eval/README.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
