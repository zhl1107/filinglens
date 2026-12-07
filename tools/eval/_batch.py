# -*- coding: utf-8 -*-
"""一次性脚本：把 66 条判定写成 label_diff.py --apply 能吃的小文件。

顺序与 tools/eval/samples.json 里 samples 的顺序严格一致（序号即下标 + 1）。
写完会打印各 kind×stratum 的分布做交叉校验，防止整体错位。

本文件记录的是**第二轮**判定 —— 内核修掉「页码串句」「纯标点」两类缺陷之后
重新抽的样本。第一轮的 66 条判定冻结在 `tools/eval/baseline-mvp8/labels.json`，
随时可以用 `eval_metrics.py --dir tools/eval/baseline-mvp8` 重算。

为什么要留两轮：抽样是跟着内核分类走的，改了内核样本必然重抽，
两次不是同一批句子，只能比「指标」不能比「逐条」—— 这条局限写在
README 的「已知限制 26」里，留两轮就是为了让这句话可验证，而不是嘴上说说。
"""
import json
from collections import Counter
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parent.parent
SAMPLES = EVAL_DIR / "samples.json"
OUT = EVAL_DIR / "batch.json"

Y, N, U = "y", "n", "u"

rows = [
    # ---------------- AAPL ----------------
    (Y, "删掉了「缓释能力有限」这个分句，是真实编辑"),
    (Y, "同一处论述被重写并合并，内容确实变了"),
    (Y, "逐字相同"),
    (N, "新版把「gross margins」扩成「net sales and gross margins」，风险范围实质扩大 —— 漏报"),
    (N, "旧版有同义句（0.18 / 0.50 各一条），属改写漏配而非真新增"),
    (Y, "旧版该句确已消失，另一期最像的只有 0.29"),
    # ---------------- EVO（MD&A） ----------------
    (Y, "EBITDA 调节表年份整体前移，数字全变"),
    (Y, "毛利率由 7.3%/(4.8)% 改为 26.0%/7.3%"),
    (Y, "只删掉 partnered/unpartnered 限定词，风险含义未变"),
    (N, "「will be provided」→「was provided」，未来义务变成已完成事实 —— 漏报"),
    (Y, "新增 2025 年 7 月终止 €250M 授信额度的事实"),
    (Y, "旧版经营现金流来源那段已消失"),
    # ---------------- EVO（risk_factors） ----------------
    (Y, "现金及投资 396.8M→476.4M，日期与数字都变了"),
    (Y, "同一 HR 风险按 2024/2025 情形重写"),
    (Y, "逐字相同（含原文笔误 the our business）"),
    (Y, "intellectual property rights→IP rights，纯缩写"),
    (Y, "新增「已就很可能发生的负债计提」的表述"),
    (Y, "旧版「已优先推进战略重置」那句已消失"),
    # ---------------- GOOGL ----------------
    (Y, "新增 significant and increasing costs and new liabilities，并删掉销售团队分句"),
    (Y, "同一句框架下违规情形清单整体换掉"),
    (Y, "逐字相同"),
    (Y, "实质未变；句首「Table of Contents Alphabet Inc.」是页眉残留（这一类还没修，见 XOM/000045/modified/001）"),
    (Y, "新增 2026 年 1 月 OECD Side-by-Side Safe Harbor 事实"),
    (Y, "旧版围绕 2023 年行政令的不确定性整段消失"),
    # ---------------- MSFT ----------------
    (Y, "句式重构，并新增 increasing use of agentic AI"),
    (Y, "同一风险重写：从「若我们提供…」改为「这些后果可能引发…」"),
    (Y, "逐字相同"),
    (N, "新版新增 fines and penalties 这一具体后果 —— 漏报"),
    (Y, "新增对半导体/网络设备/供电/制冷等具体短缺项的列举"),
    (Y, "旧版该过渡句已消失"),
    # ---------------- MU ----------------
    (Y, "同一句只是把 of the following 改成 that，确属改写的判定，但信息量为零（见「stub 引导句」问题）"),
    (N, "两句主题不同（供电短缺 vs 部署规模）；且新版句子里混进了「33 | 2026 10-K」页码页眉，是另一种伪影形态"),
    (N, "新版删掉了「pay our dividend」—— 分红义务不再出现在这句风险里 —— 漏报"),
    (N, "新版在清单里新增 energy consumption，且 increased focus→ongoing focus —— 漏报"),
    (Y, "新增「供应商中断影响运营/成本/创新」的论述"),
    (N, "旧句内容在另一期仍在（被并进含「29 | 2026 10-K」的长句，相似度被稀释到 0.22）—— 是切分伪影不是删除"),
    # ---------------- NVDA ----------------
    (Y, "may benefit→have already and may in the future benefit，且受影响的地区从 China 扩到 China/Middle East/other regions"),
    (Y, "同一投资风险重写，改动实质"),
    (Y, "逐字相同"),
    (N, "is considering→adopted「Connected Vehicle」restrictions，监管状态从提案变成已生效 —— 漏报"),
    (Y, "新增对 H200/GB200/GB300 的具体适用说明"),
    (Y, "旧版那句「IFR 会产生下列影响」的引导句已消失"),
    # ---------------- PLTR ----------------
    (Y, "合规清单从 GDPR 扩到 EU AIA/NIS2/DORA/Data Act，并新增对客户实施的挑战"),
    (Y, "新版扩充了「制造或强化误解与虚假信息」的情形"),
    (Y, "逐字相同"),
    (N, "日期与股数全变了（2024→2025、2.7M→2.2M 期权）—— 漏报"),
    (Y, "新增 EU Digital Omnibus Package 的合规不确定性"),
    (Y, "旧版「剩余合同价值/期限 5~7 年」那句已消失（最像的 0.31 是另一句讲剩余价值的定义）"),
    # ---------------- SKIN ----------------
    (Y, "「新一届政府与国会」改为「国内与国际的政治环境」，同一风险的表述整体换了"),
    (Y, "化妆品监管变化的时态与确定性都改了（已生效/2025 排期 → 预计明年/已多次推迟）"),
    (Y, "逐字相同"),
    (N, "新版句尾追加「or we could be forced into bankruptcy or liquidation」—— 新增后果 —— 漏报"),
    (Y, "新增「营销与销售受产品注册/标签/进出口等法规约束」的论述"),
    (Y, "旧版内控整改那段已消失"),
    # ---------------- SNDK ----------------
    (Y, "前十大客户占比的年份与数字整体前移（40/41/47% → 44/40/41%）"),
    (Y, "从「债务水平影响流动性」改写为「对 Flash Ventures 义务的担保」，是同一财务风险条目的替换"),
    (Y, "逐字相同"),
    (Y, "original equipment manufacturer and original design manufacturer→OEMs and OEM customers，属缩写替换（措辞变差但风险含义未变）"),
    (Y, "新增「供给约束影响产品组合/毛利率」的后果句"),
    (U, "旧句「预测需求越来越难」在另一期有 0.32 的近似句（讲多年协议提升可见度），但截断后看不全，无法确定是改写还是真删"),
    # ---------------- XOM ----------------
    (N, "新版只是句首粘了页眉「Table of Contents Financial Table of Contents」，正文一字未变 —— 是伪影不是改动"),
    (Y, "新增 licensing 与「受资助团体间接影响审批」的情形"),
    (Y, "consumer demand→customer or consumer demand，属并列近义词，风险含义未变"),
    (N, "政策类别从 energy and climate 变成 energy, security, and climate —— 新增「安全」这一维度 —— 漏报"),
    (N, "旧版有同一句话的早期版本（0.29，被插入成分稀释后低于配对下限），是改写被拆成一删一加"),
    (Y, "旧版「净零的定义」那句已消失"),
]

samples = json.loads(SAMPLES.read_text(encoding="utf-8"))["samples"]
assert len(samples) == len(rows), f"样本 {len(samples)} 条，判定 {len(rows)} 条，对不上"

batch = [{"id": s["id"], "label": lab, "why": why} for s, (lab, why) in zip(samples, rows)]
OUT.write_text(json.dumps(batch, ensure_ascii=False, indent=2), encoding="utf-8")

stat = Counter()
for s, (lab, _) in zip(samples, rows):
    stat[(s["kind"], s["stratum"], lab)] += 1
print(f"已写出 {len(batch)} 条 → {OUT.relative_to(ROOT)}\n")
for kind in ("modified", "unchanged", "added", "removed"):
    for stratum in ("uniform", "boundary"):
        y, n, u = (stat[(kind, stratum, k)] for k in (Y, N, U))
        if y or n or u:
            extra = f"  u={u}" if u else ""
            print(f"  {kind:<10} {stratum:<9} y={y} n={n}{extra}  判对率 {y/(y+n):.1%}")
print(f"\n  合计 y={sum(1 for r in rows if r[0]==Y)} n={sum(1 for r in rows if r[0]==N)} "
      f"u={sum(1 for r in rows if r[0]==U)}")
