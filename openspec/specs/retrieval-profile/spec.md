# retrieval-profile Specification

## Purpose

按问句形态分化检索参数（否定/条款类放宽召回面），并在命中切片后自动并入同文档相邻切片——
两件事共同解决「库里其实有、就差一点没进来」的擦边漏召回，同时不改变普通问句的任何行为。

## Requirements

### Requirement: 按问句形态分化检索参数

系统 MUST 在检索前用确定性正则（不调用模型）把问句分为 `neg` / `clause` / `default` 三种形态；
`neg` 与 `clause` 形态的检索使用 `top_k=10`、`score_threshold=0.05`，`default` 形态沿用全局默认
（`SEARCH_TOP_K=5` / `RERANK_SCORE_THRESHOLD=0.1`）。形态判定只依赖问句文本与意图结果，
MUST NOT 接受任何调用方传入的参数。本轮实际使用的参数 MUST 记录在落库轨迹的
`rerank.effective_top_k` / `rerank.effective_threshold` 字段中。

#### Scenario: 否定类问句放宽参数

- **WHEN** 用户问「报销超过 30 天是不是就不能报销了？」（命中否定词表），主检索照常执行
- **THEN** 落库轨迹的 `rerank.effective_top_k` 为 `10`，`rerank.effective_threshold` 为 `0.05`
- **AND** 观察边界是落库字段

#### Scenario: 条款类问句放宽参数

- **WHEN** 用户问「差旅报销的办理流程」，命中条款词表
- **THEN** 落库轨迹的 `rerank.effective_top_k` 为 `10`，`rerank.effective_threshold` 为 `0.05`
- **AND** 观察边界是落库字段

#### Scenario: 普通问句保持默认参数

- **WHEN** 用户问「员工使用公司账号，有哪些明令禁止的行为？」（未命中 neg/clause 词表）
- **THEN** 落库轨迹的 `rerank.effective_top_k` 为 `5`，`rerank.effective_threshold` 为 `0.1`
- **AND** 观察边界是落库字段

#### Scenario: 放宽后的阈值仍是硬判定

- **WHEN** neg/clause 形态检索的最高重排分低于 `0.05`
- **THEN** 该轮仍为 `zero_recall`，行为与放宽前一致（放宽不等于取消判定）
- **AND** 观察边界是落库字段

#### Scenario: 形态判定不接受外部参数

- **WHEN** 同一问句从同步 `/ask` 与流式 `/ask/stream` 两个入口进入
- **THEN** 两者的形态与实际使用的检索参数一致（形态只由问句文本决定）
- **AND** 观察边界是落库字段

### Requirement: 检索参数分化不得使既有行为劣化

`default` 形态的检索行为 MUST 与本变更前的行为完全一致（同参数、同排序、同过滤）；
neg/clause 形态放宽后，若最高重排分仍低于放宽后的阈值，系统 MUST 保持零召回拒答不变。

#### Scenario: 普通问句逐字段快照对比

- **WHEN** 任一未命中词表的问句走完整问答链路
- **THEN** 落库轨迹的 `decision` / `docs_returned` / `sources_count` / `top1_before_filter` / `threshold`
  与改造前基线（同一问句）完全一致
- **AND** 观察边界是落库字段
