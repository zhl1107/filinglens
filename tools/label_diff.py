# -*- coding: utf-8 -*-
"""
给差异检测内核的抽样结果**打标签**（MVP-8 评估集的第二半）。

样本由 `tools/eval_build.py` 生成，本脚本只负责收集判定结果。

判定口径（必须统一，否则算出来的数字没意义）
--------------------------------------------
对 `samples.json` 里的一条，问的问题**只有一个**：**内核这个判定对不对？**

| kind | 内核的主张 | 判 `y`（对了） | 判 `n`（错了） |
|---|---|---|---|
| `modified` | 这两句是同一句，被改写 | 确实是同一处内容、文本真的变了 | ① 其实两句无关（硬凑成对）② 其实是一字未变（归一化没吃掉差异）③ 截断/串行导致看着像改 |
| `unchanged` | 这两句实质未变 | 逐字或仅标点大小写差异 | 内容真的变了（数字/主体/条件），只是词面还够像 —— **漏报，最严重** |
| `added` | 这一期新写进去的，上一期没有 | 上一期确实找不到对应内容 | 上一期有近似句（看 `context`），其实是改写漏配 |
| `removed` | 这一期删掉的，上一期有 | 这一期确实找不到对应内容 | 这一期有近似句，其实是改写漏配 |

`u`（说不准）要慎用但别硬猜：截断导致看不全、或原文本身有歧义，就标 `u`。
**`u` 不计入精确率分母，但会在报告里单独列出来** —— 藏起来等于自欺。

用法
----
    # 看进度
    ./.venv/Scripts/python.exe tools/label_diff.py --list

    # 交互式标（一条一条来，每标一条立刻落盘）
    ./.venv/Scripts/python.exe tools/label_diff.py --by "张三"

    # 把待标清单导出成可离线阅读的文本（发给别人标时用）
    ./.venv/Scripts/python.exe tools/label_diff.py --export-md

    # 批量导入（格式见 --export-md 的输出；也方便让脚本/模型初标后再人工复核）
    ./.venv/Scripts/python.exe tools/label_diff.py --apply batch.json --by "模型初标（未人工复核）"
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "tools" / "eval"
SAMPLES = EVAL_DIR / "samples.json"
LABELS = EVAL_DIR / "labels.json"

VALID = {"y", "n", "u"}
KIND_HINT = {
    "modified": "内核主张：这两句是同一句、被改写了",
    "unchanged": "内核主张：这两句实质未变",
    "added": "内核主张：这一期新写的，上一期没有",
    "removed": "内核主张：这一期删掉的，上一期有",
}


def load_samples() -> dict:
    if not SAMPLES.exists():
        raise SystemExit("缺少 tools/eval/samples.json —— 先跑 tools/eval_build.py")
    data = json.loads(SAMPLES.read_text(encoding="utf-8"))
    # id 是标注结果唯一的对齐键。一旦重复，后标的那条会覆盖先标的，
    # 而且是静默发生 —— 总数看着对得上，被覆盖的却是判错样本，指标会被悄悄抬高。
    seen, dup = set(), []
    for s in data.get("samples", []):
        if s["id"] in seen:
            dup.append(s["id"])
        seen.add(s["id"])
    if dup:
        raise SystemExit(
            f"❌ samples.json 里有 {len(dup)} 个重复 id，不能标注（会互相覆盖）：\n   "
            + "\n   ".join(sorted(set(dup))[:5])
        )
    return data


def load_labels() -> dict:
    if LABELS.exists():
        return json.loads(LABELS.read_text(encoding="utf-8"))
    return {"labeled_by": None, "updated_at": None, "labels": {}}


def save_labels(data: dict) -> None:
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    LABELS.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def show(item: dict, idx: int = 0, total: int = 0) -> None:
    head = f"[{idx}/{total}] " if total else ""
    print("\n" + "─" * 72)
    print(f"{head}{item['id']}   ({item['ticker']} {item['pair']})")
    band = ""
    if item.get("similarity") is not None:
        band = f"  相似度 {item['similarity']}"
    print(f"{KIND_HINT[item['kind']]}   层：{item['stratum']}{band}")
    print("─" * 72)
    if item.get("old"):
        print(f"旧：{item['old']}")
    if item.get("new"):
        print(f"新：{item['new']}")
    if item.get("context"):
        print("另一期最像的几句：")
        for c in item["context"]:
            print(f"  ({c['similarity']:.3f}) {c['text']}")


def cmd_list(samples: dict, labels: dict) -> int:
    total = len(samples["samples"])
    got = sum(1 for s in samples["samples"] if s["id"] in labels["labels"])
    print(f"样本 {total} 条，已标 {got} 条，剩 {total - got} 条")
    print(f"标注者：{labels.get('labeled_by') or '(未设置)'}")
    by = {}
    for s in samples["samples"]:
        rec = labels["labels"].get(s["id"])
        key = (s["kind"], s["stratum"])
        d = by.setdefault(key, {"n": 0, "y": 0, "x": 0, "u": 0})
        d["n"] += 1
        if rec:
            d[rec["label"] if rec["label"] in "yxu" else "x"] += 1
    print(f"\n{'类别':<12}{'层':<10}{'总数':>6}{'已判对':>8}{'已判错':>8}{'说不准':>8}{'未标':>6}")
    for (kind, stratum), d in sorted(by.items()):
        done = d["y"] + d["x"] + d["u"]
        print(f"{kind:<12}{stratum:<10}{d['n']:>6}{d['y']:>8}{d['x']:>8}"
              f"{d['u']:>8}{d['n'] - done:>6}")
    return 0


def cmd_interactive(samples: dict, labels: dict, by: str | None) -> int:
    if by:
        labels["labeled_by"] = by
    todo = [s for s in samples["samples"] if s["id"] not in labels["labels"]]
    if not todo:
        print("全部标完了。跑 tools/eval_metrics.py 看指标。")
        return 0
    print(f"共 {len(todo)} 条待标。y=对了  n=错了  u=说不准  s=跳过  q=保存退出")
    for i, item in enumerate(todo, 1):
        show(item, i, len(todo))
        while True:
            ans = input("判定 [y/n/u/s/q] > ").strip().lower()
            if ans == "q":
                save_labels(labels)
                print("已保存，退出。")
                return 0
            if ans == "s":
                break
            if ans in VALID:
                why = input("理由（可空）> ").strip()
                labels["labels"][item["id"]] = {
                    "label": ans, "why": why,
                    "at": datetime.now().isoformat(timespec="seconds"),
                }
                save_labels(labels)          # 每条立刻落盘，标到一半崩了不丢
                break
            print("  只接受 y / n / u / s / q")
    save_labels(labels)
    print(f"\n标完了。跑 tools/eval_metrics.py 看指标。")
    return 0


def cmd_export_md(samples: dict, labels: dict) -> int:
    """导出成纯文本清单：人可以离线读，也可以作为批量导入的模板。"""
    out_path = EVAL_DIR / "待标清单.md"
    lines = [
        "# 差异内核评估 · 待标清单",
        "",
        "每条只需回答一个问题：**内核这个判定对不对？**",
        "把结果填进同目录的 `batch.json`（格式见文末），再跑：",
        "`tools/label_diff.py --apply batch.json --by \"你的名字\"`",
        "",
        f"共 {len(samples['samples'])} 条。",
        "",
    ]
    for item in samples["samples"]:
        rec = labels["labels"].get(item["id"])
        mark = f"（已标：{rec['label']}）" if rec else ""
        lines += [f"## {item['id']} {mark}", ""]
        if item.get("similarity") is not None:
            lines.append(f"- 相似度 **{item['similarity']}** · 层 {item['stratum']}")
        lines.append(f"- {KIND_HINT[item['kind']]}")
        if item.get("old"):
            lines += ["", "**旧**", "", "> " + item["old"]]
        if item.get("new"):
            lines += ["", "**新**", "", "> " + item["new"]]
        if item.get("context"):
            lines += ["", "**另一期最像的几句**", ""]
            lines += [f"- ({c['similarity']:.3f}) {c['text']}" for c in item["context"]]
        lines += ["", "- 判定：____（y=对了 / n=错了 / u=说不准）", "", "---", ""]
    lines += [
        "## 批量导入格式",
        "",
        "```json",
        '[{"id": "NVDA/000021/modified/001", "label": "y", "why": "确是同一句改写"},',
        ' {"id": "NVDA/000021/added/005", "label": "n", "why": "上一期有近似句，是改写漏配"}]',
        "```",
        "",
    ]
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"写到 {out_path}（{len(samples['samples'])} 条）")
    return 0


def cmd_apply(samples: dict, labels: dict, path: Path, by: str | None) -> int:
    batch = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(batch, dict):
        batch = batch.get("labels") or []
    known = {s["id"] for s in samples["samples"]}
    if by:
        labels["labeled_by"] = by
    ok = bad = 0
    for row in batch:
        sid, lab = row.get("id"), str(row.get("label", "")).lower()
        if sid not in known:
            print(f"  ⚠ 未知 id，跳过：{sid}")
            bad += 1
            continue
        if lab not in VALID:
            print(f"  ⚠ 非法 label『{lab}』，跳过：{sid}")
            bad += 1
            continue
        labels["labels"][sid] = {
            "label": lab, "why": row.get("why", ""),
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        ok += 1
    save_labels(labels)
    print(f"导入 {ok} 条，跳过 {bad} 条（标注者：{labels.get('labeled_by') or '未设置'}）")
    return 0 if not bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="只看进度")
    ap.add_argument("--by", help="标注者（写进 labels.json，报告里会显示）")
    ap.add_argument("--export-md", action="store_true", help="导出待标清单为 markdown")
    ap.add_argument("--apply", type=Path, help="批量导入一个 json 标签文件")
    ap.add_argument("--show", help="打印某一条的完整内容")
    args = ap.parse_args()

    samples = load_samples()
    labels = load_labels()

    if args.show:
        for item in samples["samples"]:
            if item["id"] == args.show:
                show(item)
                print("\n已标：", labels["labels"].get(item["id"]))
                return 0
        print(f"没有这个 id：{args.show}")
        return 1
    if args.list:
        return cmd_list(samples, labels)
    if args.export_md:
        return cmd_export_md(samples, labels)
    if args.apply:
        return cmd_apply(samples, labels, args.apply, args.by)
    return cmd_interactive(samples, labels, args.by)


if __name__ == "__main__":
    raise SystemExit(main())
