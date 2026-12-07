# edgartools 架构解剖

> 对象：`dgunning/edgartools`（MIT），v6.x，解压后 `edgar/` 约 **15 万行 Python**。
> 本地副本：`C:\Users\Windows\WorkBuddy\rea\_reference\edgartools`（只读参考，不复制代码）。
> 解剖目的：确认哪些白送、哪些要自己写、我们的增量接口在哪。

---

## 一、一句话结论

**数据层已经全部解决。** 一行代码就能拿到 10-K 的 Item 1A 风险因素全文：

```python
from edgar import Company
tenk = Company("NVDA").get_filings(form="10-K").latest().obj()
text = tenk.risk_factors          # Item 1A 全文，或 None
mda  = tenk.management_discussion # Item 7 MD&A
```

我们不需要重写任何 XBRL 解析、章节定位、财年对齐。**增量只存在于「跨期差异检测」这一层，
以及「面向终端用户的可视化应用」这个形态上。**

---

## 二、模块地图

```
edgar/
├─ company_reports/     报告级对象（ten_k.py / ten_q.py / twenty_f.py …）
│  └─ ten_k.py          TenK 类：.risk_factors / .management_discussion / .sections
├─ documents/           HTML 解析器 v2.0（章节抽取的核心）
│  ├─ extractors/       8 种章节检测策略（pattern / toc / heading / hybrid …）
│  ├─ ranking/          章节判定打分
│  └─ README.md         架构说明（strategy-based，10x 性能）
├─ xbrl/                XBRL 引擎
│  ├─ statements.py     报表构建（3823 行，最大的文件）
│  ├─ facts.py          事实查询
│  └─ stitching/        多期拼接（跨期对齐的底层能力）
├─ standardization/     XBRL tag 归一化
│  └─ synonym_groups.py 59 个内置同义词组
├─ ttm/                 TTM / Q4 推导 / 拆股调整
├─ entity/              Company 对象与事实检索
└─ ai/                  它自带的 AI 层（含 MCP server 与评估框架）
```

---

## 三、三条核心链路

### 链路 1：章节抽取（`documents/`）

10-K 的 Item 定位是这个库最脏最厚的活，它做了 8 种策略：

| 策略 | 文件 | 用途 |
|---|---|---|
| 模式匹配 | `pattern_section_extractor.py` | 主力策略，覆盖全部 Item 格式 |
| 目录分析 | `toc_section_extractor.py`（2242 行） | 从 TOC 反推章节页范围 |
| 标题检测 | `heading_section_detector.py` | 按标题层级切分 |
| 混合 | `hybrid_section_detector.py` | 多策略投票 |
| 交叉引用索引 | `index_section_detector.py` | GE、Henry Schein 这类用索引表的公司 |

**它踩过的坑（我们直接受益，不用再踩）**：

- 合并 Item：`"Items 1 and 2. Business and Properties"` 是一节装两个 Item
- Part 归属校验：Item 1 只可能在 Part I，防止误映射到 `part_ii_item_1`（issue #821）
- 大小写：`Item 1` / `ITEM 1` / `item 1` 必须等价（issue #454）
- Cross Reference Index 格式：少数公司不用标准标题，要用索引表定位
- HTML 泄漏：某些路径曾返回 1.7MB 原始 `<div>`，必须在返回前转文本

> 这些边界情况说明：**章节抽取看起来简单，实际是长尾地狱。**
> 自己写一个"能跑 80% 情况"的版本可能只要一天，
> 但剩下 20% 会吃掉你几个月——用它的。

### 链路 2：XBRL tag 归一化（`standardization/`）

不同公司对同一个财务概念用不同 tag。它内置了 **59 个同义词组**：

```python
from edgar.standardization import get_synonym_groups
synonyms = get_synonym_groups()
synonyms.get_group('revenue').synonyms
# ['RevenueFromContractWithCustomerExcludingAssessedTax', 'Revenues', ...]
```

覆盖四个大类：利润表（17 组）、资产负债表（19 组）、现金流（9 组）、股本（3 组）。

**关键设计**：只解决 "tag 身份" 问题，不解决计算概念、期间选择、数值聚合——
那三件事分别交给 statement 层和调用方。职责切得很干净。

**一个我们必须知道的限制**：带自定义前缀的扩展标签（如 `orcl:Revenues`）被视为**不同概念**，
不匹配任何内置同义词。这意味着对所有使用扩展 taxonomy 的公司，
归一化会失效——**这是我们做差异检测时要处理的真实边界。**

### 链路 3：TTM 与财年对齐（`ttm/`）

比预期完整得多，除了 TTM 还有：

- **Q4 推导**：公司只报 YTD 累计值时，用 `Q4 = FY - YTD_9M` 反推
- **EPS 的 Q4 推导**：EPS 不能直接相减（股数在变），要用 `Q4_shares = 4×FY_shares - 3×YTD9_shares`
- **拆股自动检测与调整**：EPS 除以累计比例，股数乘以累计比例
- **数据质量标记**：`has_gaps` / `has_calculated_q4` / `warning`

> 这一层直接命中我最初想说的"财年错位"难点——**它已经做完了**。
> 而且做得比我想的深：我原来只想到对齐，它连拆股和 YTD 拆季度都处理了。

---

## 四、一个必须知道的意外发现：它自带 AI 层

`edgar/ai/` 里已经有一套完整的 AI 基础设施：

```
ai/
├─ mcp/           MCP server（可被 AI 客户端直接调用）
├─ skills/        skill 定义与报告模板
├─ evaluation/    完整评估框架
│  ├─ harness.py      测试运行器
│  ├─ evaluators.py   评分器
│  ├─ judge.py        LLM 裁判
│  ├─ test_cases.py   测试用例
│  └─ constitution.py 评估准则
└─ core.py
```

另外 `TenK.to_context(detail='minimal'|'standard'|'full')` 是专门为 LLM 优化的上下文输出接口。

**这修正了我之前的一个判断**：我说"LLM + 财报"是空位——不准确。
edgartools 在 AI 层已经有布局，而且有评估框架。

**但空位依然成立，而且更精确了**：

| | edgartools 提供 | 我们需要做 |
|---|---|---|
| 拿到 Item 1A 全文 | ✅ `tenk.risk_factors` | — |
| LLM 通用问答 / 摘要 | ✅ `ai/` 层 | — |
| **跨年差异检测（新增/删除/修改了什么）** | ❌ | **← 这是增量** |
| **面向终端用户的可视化应用** | ❌（是库，不是产品） | **← 这是增量** |
| **中文语境呈现** | ❌ | **← 这是增量** |

---

## 五、可复用 vs 需自建

### 直接复用（白送）

| 能力 | 入口 |
|---|---|
| 公司对象与文件列表 | `Company("AAPL").get_filings(form="10-K")` |
| 10-K 章节 | `tenk.risk_factors` / `.management_discussion` / `.sections` |
| 标记文本转换 | `filing.markdown()` / `filing.text()` |
| 财务报表 | `company.income_statement(period='ttm')` |
| tag 归一化 | `get_synonym_groups().get_group('revenue')` |
| 限速与缓存 | 内置，`set_identity()` 后自动生效 |

### 需要自建（我们的活）

1. **段落级对齐算法** —— 把去年的 N 段和今年的 M 段配对。这是内核里第一难的部分。
2. **变化性质判定** —— 区分「实质性变化」与「措辞润色」（`may` → `could` 算不算变？）。
3. **反幻觉的 LLM 封装** —— 只让它输出结构化 JSON + 原文引用，算术一律交给 Python。
4. **评估集** —— 人工标注 20–30 个案例，报告准确率。个人项目里几乎没人做，简历最加分。
5. **Flask 应用 + 前端** —— 图表呈现与交互。
6. **中文呈现层** —— 术语对照与阅读习惯适配。

---

## 六、我们的增量接口

```
┌─────────────────────────────────────────────┐
│  用户看到：K 线图 + 财报变化清单 + 原文引用    │  ← 我们做
├─────────────────────────────────────────────┤
│  差异检测：段落对齐 + 变化判定 + LLM 结构化    │  ← 我们做（内核）
├─────────────────────────────────────────────┤
│  edgartools：tenk.risk_factors / financials   │  ← 白送
├─────────────────────────────────────────────┤
│  SEC EDGAR：原始披露数据                      │  ← 白送
└─────────────────────────────────────────────┘
```

**我们只写中间那一层薄的，加最上面那一层看得见的。**

---

## 七、使用注意

- SEC 要求 `User-Agent` 带联系方式：`from edgar import set_identity; set_identity("name email")`
- 官方建议 **≤10 请求/秒**，库内已做限速与缓存
- 国内访问 `data.sec.gov` 需走代理 `http://127.0.0.1:7897`
- 库要求 **Python ≥ 3.11**（本机 anaconda 3.13.5 满足）
- 参考副本只读，**不复制代码进项目**，通过 `pip install edgartools` 引用
