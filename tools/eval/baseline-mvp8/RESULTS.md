# 差异检测内核 · 评估结果

> 本文件由 `tools/eval_metrics.py --write` 生成，**不要手改**。
> 重跑评估后重新生成即可，避免 README 里的数字和实际对不上。

- 样本：66 条（已标 66 条）
- 抽样：seed=20261017，RELATED=0.34 / UNCHANGED=0.82，11 组年报对
- 标注者：**模型初标（未人工复核）**

## 分类别看

| 类别 | 层 | 条数 | 判对 | 判错 | 判对率 [Wilson 95%] |
|---|---|---|---|---|---|
| 改写（同一句被改） | 均匀层 | 11 | 8 | 3 | 72.7% [43.4%, 90.3%] |
| 改写（同一句被改） | 边界层 | 11 | 10 | 1 | 90.9% [62.3%, 98.4%] |
| 新增（上期没有） | 均匀层 | 11 | 10 | 1 | 90.9% [62.3%, 98.4%] |
| 删除（本期没有） | 均匀层 | 11 | 11 | 0 | 100.0% [74.1%, 100.0%] |
| 未变（实质没动） | 均匀层 | 11 | 11 | 0 | 100.0% [74.1%, 100.0%] |
| 未变（实质没动） | 边界层 | 11 | 6 | 5 | 54.5% [28.0%, 78.7%] |

## 合并口径

| 口径 | 含义 | 结果 |
|---|---|---|
| 变更类精确率 | 报出来的变更有多少是真的 | 39/44 88.6% [76.0%, 95.0%] |
| 未变类特异度 | 说「没变」的里面有多少真的没变 | 17/22 77.3% [56.6%, 89.9%] |
| 总体判对率 | — | 56/66 84.8% [74.3%, 91.6%] |

## 判错的样本

### 改写（同一句被改）（4 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `MU/000023/risk_factors/modified/001` | 均匀层 | 0.8182 | 只多了一个逗号，normalize 没吃掉标点差异，属噪声 —— 应判未变 |
| `PLTR/000011/risk_factors/modified/001` | 均匀层 | 0.6491 | 旧版「42」页码把两句并成一句，相似度被稀释；实际只是措辞微调，属切分 artifact |
| `SKIN/017376/risk_factors/modified/001` | 均匀层 | 0.6512 | 旧版「42」页码把正文与下一节标题并进同一句，差异全是串行 artifact |
| `SKIN/017376/risk_factors/modified/002` | 边界层 | 0.3462 | 「Any of the above may…」与「If we fail to manage our inventory…」是两句无关的话，被硬凑成对 |

### 新增（上期没有）（1 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `AAPL/000079/risk_factors/added/005` | 均匀层 | — | 旧版有同义句「There can be no assurance as to the outcome of these examinations」(0.18) 与「The outcome of litigation ... is inherently uncertain」(0.50)，属改写漏配 |

### 未变（实质没动）（5 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `AAPL/000079/risk_factors/unchanged/004` | 边界层 | 0.8857 | 新版把「gross margins」扩成「net sales and gross margins」，风险范围实质扩大 —— 漏报 |
| `EVO/040767/management_discussion/unchanged/004` | 边界层 | 0.8235 | 「will be provided」→「was provided」，由未来义务变成已完成事实，实质变了 —— 漏报 |
| `MSFT/323660/risk_factors/unchanged/004` | 边界层 | 0.8529 | 新版新增 fines and penalties 这一具体后果，实质变了 —— 漏报 |
| `NVDA/000021/risk_factors/unchanged/004` | 边界层 | 0.8571 | 新版在诉讼类型清单里新增 intellectual property，范围扩大 —— 漏报 |
| `XOM/000045/risk_factors/unchanged/004` | 边界层 | 0.8611 | alternative energy sources→solutions to reduce emissions，所指范围实质变了 —— 漏报 |

