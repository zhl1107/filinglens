"""
差异检测质量诊断 —— 用来判断结果是真的变化，还是段落切分造成的假阳性。

用法：.venv\\Scripts\\python.exe diagnose_diff.py NVDA
"""

from __future__ import annotations

import os
import sys

PROXY = os.environ.get("FILINGLENS_PROXY", "http://127.0.0.1:7897")
if PROXY:
    os.environ.setdefault("HTTP_PROXY", PROXY)
    os.environ.setdefault("HTTPS_PROXY", PROXY)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core import edgar_client, filing_diff  # noqa: E402

TICKER = sys.argv[1] if len(sys.argv) > 1 else "NVDA"

pair = edgar_client.get_latest_two(TICKER, section="risk_factors")
if pair is None:
    print("不足两期，无法诊断")
    raise SystemExit(1)

older, old_text, newer, new_text = pair
old_paras = filing_diff.split_paragraphs(old_text)
new_paras = filing_diff.split_paragraphs(new_text)
result = filing_diff.diff_texts(old_text, new_text)
s = result.stats

print("=" * 70)
print(f"{TICKER}  风险因素跨期诊断")
print(f"{older.period or older.filing_date} → {newer.period or newer.filing_date}")
print("=" * 70)

print(f"\n段落统计：上期 {s['old_total']} · 本期 {s['new_total']}")
for name, arr in (("上期", old_paras), ("本期", new_paras)):
    lens = sorted(len(p) for p in arr)
    if lens:
        print(f"  {name}段落长度：最短 {lens[0]} / 中位 {lens[len(lens)//2]} / 最长 {lens[-1]} 字符")

print(f"\n变化：新增 {s['added']} · 删除 {s['removed']} · 改动 {s['modified']} · 未变 {s['unchanged']}")

print("\n" + "=" * 70)
print("【A】判定为「新增」的前 4 条全文 —— 检查是不是真的新风险")
print("=" * 70)
for i, t in enumerate(result.added[:4], 1):
    print(f"\n--- 新增 {i}（{len(t)} 字符）---")
    print(t[:700])

print("\n" + "=" * 70)
print("【B】判定为「删除」的前 4 条全文")
print("=" * 70)
for i, t in enumerate(result.removed[:4], 1):
    print(f"\n--- 删除 {i}（{len(t)} 字符）---")
    print(t[:700])

print("\n" + "=" * 70)
print("【C】判定为「改动」的 3 条全文对照 —— 检查是不是切分错位造成的假阳性")
print("=" * 70)
for m in result.modified[:3]:
    print(f"\n===== 相似度 {m.similarity} | 旧 {len(m.old_text)} 字符 / 新 {len(m.new_text)} 字符 =====")
    print(f"\n[旧] {m.old_text[:900]}")
    print(f"\n[新] {m.new_text[:900]}")

print("\n" + "=" * 70)
print("【D】判定为「未变」的样本，确认没有漏掉真变化（抽 2 条）")
print("=" * 70)
unchanged_pairs = []
old_norm = [filing_diff.normalize(p) for p in old_paras]
new_norm = [filing_diff.normalize(p) for p in new_paras]
for i, o in enumerate(old_norm):
    for j, n in enumerate(new_norm):
        sc = filing_diff.similarity(o, n)
        if sc >= filing_diff.UNCHANGED_THRESHOLD:
            unchanged_pairs.append((sc, i, j))
unchanged_pairs.sort(reverse=True)
for sc, i, j in unchanged_pairs[:2]:
    print(f"\n--- 相似度 {sc:.4f} ---")
    print(f"[旧 {len(old_paras[i])} 字符] {old_paras[i][:400]}")
    print(f"[新 {len(new_paras[j])} 字符] {new_paras[j][:400]}")
