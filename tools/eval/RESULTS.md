# 差异检测内核 · 评估结果

> 本文件由 `tools/eval_metrics.py --write` 生成，**不要手改**。
> 重跑评估后重新生成即可，避免 README 里的数字和实际对不上。

- 样本：66 条（已标 66 条）
- 抽样：seed=20261017，RELATED=0.34 / UNCHANGED=0.82，11 组年报对
- 标注者：**模型初标（未人工复核）**

## 分类别看

| 类别 | 层 | 条数 | 判对 | 判错 | 判对率 [Wilson 95%] |
|---|---|---|---|---|---|
| 改写（同一句被改） | 均匀层 | 11 | 10 | 1 | 90.9% [62.3%, 98.4%] |
| 改写（同一句被改） | 边界层 | 11 | 10 | 1 | 90.9% [62.3%, 98.4%] |
| 新增（上期没有） | 均匀层 | 11 | 9 | 2 | 81.8% [52.3%, 94.9%] |
| 删除（本期没有） | 均匀层 | 11 | 9 | 1 | 90.0% [59.6%, 98.2%] |
| 未变（实质没动） | 均匀层 | 11 | 10 | 1 | 90.9% [62.3%, 98.4%] |
| 未变（实质没动） | 边界层 | 11 | 3 | 8 | 27.3% [9.7%, 56.6%] |

## 合并口径

| 口径 | 含义 | 结果 |
|---|---|---|
| 变更类精确率 | 报出来的变更有多少是真的 | 38/43 88.4% [75.5%, 94.9%] |
| 未变类特异度 | 说「没变」的里面有多少真的没变 | 13/22 59.1% [38.7%, 76.7%] |
| 总体判对率 | — | 51/65 78.5% [67.0%, 86.7%] |

## 判错的样本

### 改写（同一句被改）（2 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `MU/000023/risk_factors/modified/002` | 边界层 | 0.3478 | 两句主题不同（供电短缺 vs 部署规模）；且新版句子里混进了「33 | 2026 10-K」页码页眉，是另一种伪影形态 |
| `XOM/000045/risk_factors/modified/001` | 均匀层 | 0.5 | 新版只是句首粘了页眉「Table of Contents Financial Table of Contents」，正文一字未变 —— 是伪影不是改动 |

### 新增（上期没有）（2 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `AAPL/000079/risk_factors/added/005` | 均匀层 | — | 旧版有同义句（0.18 / 0.50 各一条），属改写漏配而非真新增 |
| `XOM/000045/risk_factors/added/005` | 均匀层 | — | 旧版有同一句话的早期版本（0.29，被插入成分稀释后低于配对下限），是改写被拆成一删一加 |

### 删除（本期没有）（1 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `MU/000023/risk_factors/removed/006` | 均匀层 | — | 旧句内容在另一期仍在（被并进含「29 | 2026 10-K」的长句，相似度被稀释到 0.22）—— 是切分伪影不是删除 |

### 未变（实质没动）（9 条）

| id | 层 | 相似度 | 为什么错 |
|---|---|---|---|
| `AAPL/000079/risk_factors/unchanged/004` | 边界层 | 0.8857 | 新版把「gross margins」扩成「net sales and gross margins」，风险范围实质扩大 —— 漏报 |
| `EVO/040767/management_discussion/unchanged/004` | 边界层 | 0.8235 | 「will be provided」→「was provided」，未来义务变成已完成事实 —— 漏报 |
| `MSFT/323660/risk_factors/unchanged/004` | 边界层 | 0.8529 | 新版新增 fines and penalties 这一具体后果 —— 漏报 |
| `MU/000023/risk_factors/unchanged/003` | 均匀层 | 0.9394 | 新版删掉了「pay our dividend」—— 分红义务不再出现在这句风险里 —— 漏报 |
| `MU/000023/risk_factors/unchanged/004` | 边界层 | 0.8947 | 新版在清单里新增 energy consumption，且 increased focus→ongoing focus —— 漏报 |
| `NVDA/000021/risk_factors/unchanged/004` | 边界层 | 0.8824 | is considering→adopted「Connected Vehicle」restrictions，监管状态从提案变成已生效 —— 漏报 |
| `PLTR/000011/risk_factors/unchanged/004` | 边界层 | 0.8235 | 日期与股数全变了（2024→2025、2.7M→2.2M 期权）—— 漏报 |
| `SKIN/017376/risk_factors/unchanged/004` | 边界层 | 0.875 | 新版句尾追加「or we could be forced into bankruptcy or liquidation」—— 新增后果 —— 漏报 |
| `XOM/000045/risk_factors/unchanged/004` | 边界层 | 0.8966 | 政策类别从 energy and climate 变成 energy, security, and climate —— 新增「安全」这一维度 —— 漏报 |

## 说不准（1 条，不进分母）

- `SNDK/057406/risk_factors/removed/006`：旧句「预测需求越来越难」在另一期有 0.32 的近似句（讲多年协议提升可见度），但截断后看不全，无法确定是改写还是真删

