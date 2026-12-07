# -*- coding: utf-8 -*-
"""
把 `tools/eval/labels.json` 的人工判定算成指标（MVP-8 评估集的第三半）。

为什么要单独一个脚本
--------------------
「66 条错了 10 条」这个数字本身没有意义 —— 关键是**错在哪一类、错在哪一层**。
所以本脚本只做三件事：

1. **按 类别 × 层 分开算**，不和稀泥。`modified` 判错是「误报」，`unchanged`
   判错是「漏报」，两者后果完全不同，混在一个百分比里会互相掩盖。
2. 每条都带 **Wilson 95% 置信区间**。11 条样本里错 1 条，"90.9%" 的真实含义是
   「可能低到 62%、也可能高到 98%」——不给区间就是在骗自己。
3. **把判错的样本逐条列出来**。指标是用来找问题的，不是用来报喜的。

口径（和 `label_diff.py` 的判定表一一对应）
------------------------------------------
    判对率 = y / (y + n)      # u（说不准）不进分母，单独列出

    对 `modified` / `added` / `removed`：内核主张「这里有变更」，判对率即**精确率**
                                          （错了 = 误报，让用户白看一条）
    对 `unchanged`：内核主张「这里没变」，判对率即**特异度**
                                          （错了 = 漏报，真的变更被吞掉）

用法
----
    ./.venv/Scripts/python.exe tools/eval_metrics.py
    ./.venv/Scripts/python.exe tools/eval_metrics.py --md      # 输出可直接贴进 README 的表格
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "tools" / "eval"
SAMPLES = EVAL_DIR / "samples.json"
LABELS = EVAL_DIR / "labels.json"

Z95 = 1.959963984540054

KIND_ORDER = ["modified", "added", "removed", "unchanged"]
KIND_CN = {
    "modified": "改写（同一句被改）",
    "added": "新增（上期没有）",
    "removed": "删除（本期没有）",
    "unchanged": "未变（实质没动）",
}
STRATUM_ORDER = ["uniform", "boundary"]
STRATUM_CN = {"uniform": "均匀层", "boundary": "边界层"}

# 内核主张「有变更」的三类 → 判错即误报；unchanged 主张「没变更」→ 判错即漏报
CHANGE_KINDS = ("modified", "added", "removed")


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """二项比例的 Wilson 得分区间。

    小样本、比例接近 0 或 1 时，正态近似区间会跑出 [0,1] 之外（甚至下限为负），
    Wilson 区间不会。这里 n 只有 11，必须用它。
    """
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def fmt_rate(k: int, n: int) -> str:
    """`88.6% [76.0%, 95.0%]` 这种写法 —— 点估计后面必须紧跟区间。"""
    if n == 0:
        return "—"
    lo, hi = wilson(k, n)
    return f"{k / n:.1%} [{lo:.1%}, {hi:.1%}]"


def load(dirpath: Path | None = None) -> tuple[dict, dict]:
    """读样本与判定。`dirpath` 用来指到冻结的基线目录（`tools/eval/baseline-mvp8/`），
    这样「改之前是多少」随时可以重算，不用信某个文档里手抄的数字。"""
    samples = (dirpath or EVAL_DIR) / "samples.json"
    labels = (dirpath or EVAL_DIR) / "labels.json"
    if not samples.exists():
        raise SystemExit(f"缺少 {samples} —— 先跑 tools/eval_build.py")
    if not labels.exists():
        raise SystemExit(f"缺少 {labels} —— 先跑 tools/label_diff.py 标注")
    return (
        json.loads(samples.read_text(encoding="utf-8")),
        json.loads(labels.read_text(encoding="utf-8")),
    )


def collect(samples: dict, labels: dict) -> tuple[list[dict], list[dict]]:
    """把样本与判定对上号。返回 (已标, 未标)。"""
    lab = labels.get("labels", {})
    done, todo = [], []
    for s in samples["samples"]:
        rec = lab.get(s["id"])
        if not rec:
            todo.append(s)
            continue
        done.append({**s, "label": rec["label"], "why": rec.get("why", "")})
    return done, todo


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", action="store_true", help="输出 markdown 表格（贴 README 用）")
    ap.add_argument("--write", action="store_true",
                    help="把 markdown 报告写进 tools/eval/RESULTS.md（数字现场算，避免手抄过期）")
    ap.add_argument("--errors", action="store_true", help="只列判错的样本")
    ap.add_argument("--dir", type=Path,
                    help="改到别的目录读 samples/labels（看冻结基线时用，只读不写）")
    args = ap.parse_args()

    samples, labels = load(args.dir)
    out_dir = args.dir or EVAL_DIR
    done, todo = collect(samples, labels)
    if not done:
        raise SystemExit("一条都没标 —— 先跑 tools/label_diff.py")

    # ---- 按 类别 × 层 分组 ----
    cell: dict[tuple[str, str], dict] = defaultdict(lambda: {"y": 0, "n": 0, "u": 0})
    for s in done:
        c = cell[(s["kind"], s["stratum"])]
        c[s["label"]] += 1

    if args.errors:
        return print_errors(done)

    if args.write:
        path = out_dir / "RESULTS.md"
        if args.dir and path.exists():
            raise SystemExit(f"{path} 是冻结基线，不要覆盖 —— 去掉 --write 只读")
        path.write_text(build_md(done, cell, labels, samples) + "\n", encoding="utf-8")
        print(f"已写入 {path.relative_to(ROOT)}")
        return 0

    if args.md:
        return print_md(done, cell, labels)

    # ---- 人类可读报告 ----
    print("差异检测内核 · 人工评估")
    print("=" * 78)
    print(f"样本 {len(samples['samples'])} 条，已标 {len(done)} 条"
          + (f"，**未标 {len(todo)} 条不计入**" if todo else ""))
    print(f"标注者：{labels.get('labeled_by') or '(未设置)'}")
    print(f"抽样：seed={samples.get('seed')}  "
          f"阈值 RELATED={samples['thresholds']['RELATED']} / "
          f"UNCHANGED={samples['thresholds']['UNCHANGED']}  "
          f"（{len(samples.get('pairs', []))} 组年报对）")

    print("\n" + "-" * 78)
    print(f"{'类别':<18}{'层':<8}{'条数':>5}{'判对':>5}{'判错':>5}{'说不准':>7}   判对率 [Wilson 95%]")
    print("-" * 78)
    for kind in KIND_ORDER:
        for stratum in STRATUM_ORDER:
            c = cell.get((kind, stratum))
            if not c:
                continue
            yn = c["y"] + c["n"]
            print(f"{KIND_CN[kind]:<18}{STRATUM_CN[stratum]:<8}{yn + c['u']:>5}"
                  f"{c['y']:>5}{c['n']:>5}{c['u']:>7}   {fmt_rate(c['y'], yn)}")

    # ---- 合并口径：变更检测的精确率 vs 漏报率 ----
    ch_y = sum(cell[(k, s)]["y"] for k in CHANGE_KINDS for s in STRATUM_ORDER if (k, s) in cell)
    ch_n = sum(cell[(k, s)]["n"] for k in CHANGE_KINDS for s in STRATUM_ORDER if (k, s) in cell)
    un_y = sum(cell[("unchanged", s)]["y"] for s in STRATUM_ORDER if ("unchanged", s) in cell)
    un_n = sum(cell[("unchanged", s)]["n"] for s in STRATUM_ORDER if ("unchanged", s) in cell)

    print("\n" + "-" * 78)
    print("合并口径（这才是读指标时该看的两行）")
    print("-" * 78)
    print(f"  {'变更类精确率':<16}（改写+新增+删除，报出来的变更有多少是真的）"
          f"{ch_y}/{ch_y + ch_n}  {fmt_rate(ch_y, ch_y + ch_n)}")
    print(f"  {'未变类特异度':<16}（说『没变』的里面有多少真的没变）  "
          f"{un_y}/{un_y + un_n}  {fmt_rate(un_y, un_y + un_n)}")
    tot_y, tot_n = ch_y + un_y, ch_n + un_n
    print(f"  {'总体判对率':<16}{'':<16}{''}          "
          f"{tot_y}/{tot_y + tot_n}  {fmt_rate(tot_y, tot_y + tot_n)}")

    # ---- 边界层 vs 均匀层：验证「错判集中在阈值附近」 ----
    print("\n" + "-" * 78)
    print("分层对照：边界层是不是真的更差（立项假设）")
    print("-" * 78)
    for stratum in STRATUM_ORDER:
        y = sum(cell[(k, stratum)]["y"] for k in KIND_ORDER if (k, stratum) in cell)
        n = sum(cell[(k, stratum)]["n"] for k in KIND_ORDER if (k, stratum) in cell)
        print(f"  {STRATUM_CN[stratum]:<8}{y}/{y + n}  {fmt_rate(y, y + n)}")
    print()
    for kind in KIND_ORDER:
        uc, bc = cell.get((kind, "uniform")), cell.get((kind, "boundary"))
        if not (uc and bc):
            continue
        print(f"  {KIND_CN[kind]:<18}均匀层 {fmt_rate(uc['y'], uc['y'] + uc['n'])}"
              f"   边界层 {fmt_rate(bc['y'], bc['y'] + bc['n'])}")

    # ---- 判错的逐条列出 ----
    print_errors(done)

    # ---- u 单列 ----
    us = [s for s in done if s["label"] == "u"]
    print("\n" + "-" * 78)
    print(f"说不准（{len(us)} 条，不进分母，但也不藏起来）")
    print("-" * 78)
    if not us:
        print("  无")
    for s in us:
        print(f"  {s['id']}  {s['why']}")

    # ---- 按年报对看错误是否集中 ----
    print("\n" + "-" * 78)
    print("按年报对看错误分布（错误集中在一两家 = 那家的文本有问题，不是内核普遍不行）")
    print("-" * 78)
    per_pair: dict[str, dict] = defaultdict(lambda: {"y": 0, "n": 0, "u": 0})
    for s in done:
        # 必须带 section：EVO 的 MD&A 与 risk_factors 共用同一对 accession
        per_pair[f"{s['ticker']}/{s['pair']}/{s['section']}"][s["label"]] += 1
    for key in sorted(per_pair, key=lambda k: (-per_pair[k]["n"], k)):
        d = per_pair[key]
        yn = d["y"] + d["n"]
        bar = "✗" * d["n"] or "·"
        print(f"  {key:<46}{d['y']:>3}对 {d['n']:>2}错   {fmt_rate(d['y'], yn)}  {bar}")

    print("\n跑 `tools/eval_metrics.py --md` 拿可直接贴进 README 的表格。")
    return 0


def print_errors(done: list[dict]) -> int:
    errs = [s for s in done if s["label"] == "n"]
    print("\n" + "-" * 78)
    print(f"判错的样本（{len(errs)} 条）—— 指标是用来找问题的")
    print("-" * 78)
    if not errs:
        print("  无")
        return 0
    for kind in KIND_ORDER:
        group = [s for s in errs if s["kind"] == kind]
        if not group:
            continue
        print(f"\n  【{KIND_CN[kind]}】{len(group)} 条")
        for s in group:
            sim = f"sim={s['similarity']}" if s["similarity"] is not None else ""
            print(f"    {s['id']}  {s['stratum']} {sim}")
            print(f"      → {s['why']}")
    return 0


def print_md(done: list[dict], cell: dict, labels: dict) -> int:
    print(build_md(done, cell, labels))
    return 0


def build_md(done: list[dict], cell: dict, labels: dict, samples: dict | None = None) -> str:
    """生成 markdown 报告。数字全部来自现场计算 —— 手抄的指标一定会过期。"""
    out: list[str] = []
    add = out.append
    add("# 差异检测内核 · 评估结果")
    add("")
    add("> 本文件由 `tools/eval_metrics.py --write` 生成，**不要手改**。")
    add("> 重跑评估后重新生成即可，避免 README 里的数字和实际对不上。")
    add("")
    if samples:
        add(f"- 样本：{len(samples['samples'])} 条（已标 {len(done)} 条）")
        add(f"- 抽样：seed={samples.get('seed')}，"
            f"RELATED={samples['thresholds']['RELATED']} / "
            f"UNCHANGED={samples['thresholds']['UNCHANGED']}，"
            f"{len(samples.get('pairs', []))} 组年报对")
    add(f"- 标注者：**{labels.get('labeled_by') or '未设置'}**")
    add("")
    add("## 分类别看")
    add("")
    add("| 类别 | 层 | 条数 | 判对 | 判错 | 判对率 [Wilson 95%] |")
    add("|---|---|---|---|---|---|")
    for kind in KIND_ORDER:
        for stratum in STRATUM_ORDER:
            c = cell.get((kind, stratum))
            if not c:
                continue
            yn = c["y"] + c["n"]
            add(f"| {KIND_CN[kind]} | {STRATUM_CN[stratum]} | {yn + c['u']} | {c['y']} | {c['n']} "
                f"| {fmt_rate(c['y'], yn)} |")
    ch_y = sum(cell[(k, s)]["y"] for k in CHANGE_KINDS for s in STRATUM_ORDER if (k, s) in cell)
    ch_n = sum(cell[(k, s)]["n"] for k in CHANGE_KINDS for s in STRATUM_ORDER if (k, s) in cell)
    un_y = sum(cell[("unchanged", s)]["y"] for s in STRATUM_ORDER if ("unchanged", s) in cell)
    un_n = sum(cell[("unchanged", s)]["n"] for s in STRATUM_ORDER if ("unchanged", s) in cell)
    add("")
    add("## 合并口径")
    add("")
    add("| 口径 | 含义 | 结果 |")
    add("|---|---|---|")
    add(f"| 变更类精确率 | 报出来的变更有多少是真的 | {ch_y}/{ch_y + ch_n} "
        f"{fmt_rate(ch_y, ch_y + ch_n)} |")
    add(f"| 未变类特异度 | 说「没变」的里面有多少真的没变 | {un_y}/{un_y + un_n} "
        f"{fmt_rate(un_y, un_y + un_n)} |")
    ty, tn = ch_y + un_y, ch_n + un_n
    add(f"| 总体判对率 | — | {ty}/{ty + tn} {fmt_rate(ty, ty + tn)} |")
    add("")
    add("## 判错的样本")
    add("")
    errs = [s for s in done if s["label"] == "n"]
    if not errs:
        add("无。")
    for kind in KIND_ORDER:
        group = [s for s in errs if s["kind"] == kind]
        if not group:
            continue
        add(f"### {KIND_CN[kind]}（{len(group)} 条）")
        add("")
        add("| id | 层 | 相似度 | 为什么错 |")
        add("|---|---|---|---|")
        for s in group:
            sim = f"{s['similarity']}" if s["similarity"] is not None else "—"
            add(f"| `{s['id']}` | {STRATUM_CN[s['stratum']]} | {sim} | {s['why']} |")
        add("")
    us = [s for s in done if s["label"] == "u"]
    if us:
        add(f"## 说不准（{len(us)} 条，不进分母）")
        add("")
        for s in us:
            add(f"- `{s['id']}`：{s['why']}")
        add("")
    return "\n".join(out)


if __name__ == "__main__":
    raise SystemExit(main())
