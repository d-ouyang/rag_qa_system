# Tasks

测试都写在 `tests/unit/test_retrieval_param_by_intent.py`。

**本文件所有未勾选任务的执行方式（沿用 p4.6 纪律）：**
1. 先写用例（只写断言，不写实现），再跑。跑不存在的用例得到 `no tests ran` / collection error，属**假红**，不计。
2. 红灯必须红在**断言**。ImportError / AttributeError / KeyError（`[]` 取值）都不算，先修测试到断言。
3. 写完天然就绿（反向用例）→ 改做**变异验证**，记三行：改动前 passed / 变异后 failed（断言原文 + 行号）/ 恢复后 passed。
4. 每条完成立刻勾选。变异恢复后必须 grep 确认恢复，不能只看替换函数返回。
5. 观察边界（AGENTS.md 测试缝）：落库字段（`qa_trace` / `rerank` JSON 内的字段）、API 响应 `sources`。
   不得断言内部函数调用次数。

## 1. 检索形态分类器

- [x] 1.1 `test_profile_classifier_basic`。骨架（恒 default）先行：红在断言 `assert 'default' == 'neg'`（非 ImportError，假红判据达标）。词表实现后 4 断言全绿。注意：「明令禁止的行为」样例问句含「禁止」，但它是问成文内容——「禁止」**不入 neg 词表**（词表从保守起步）。
- [x] 1.2 `test_profile_neg_overrides_clause`（样例「超过三十天不能申请报销的规定」同时命中 neg+clause）。天然绿。变异：`if False and _NEG_PATTERN...` 禁用 neg 判定 → `assert 'clause' == 'neg'` 红；恢复后 grep 确认 0 残留。
- [x] 1.3 变异验证词表有效：`_CLAUSE_PATTERN` 清空为永假正则 → `assert 'default' == 'clause'` 红。恢复时踩坑：**变异目标是未跟踪的新文件，`git checkout` 无法恢复**（pathspec 报错被 `||` 吞掉，变异态被 1349118 误提交）→ 重写文件恢复，fix-forward 提交。教训：对未跟踪文件做变异，先 `git add` 或留副本再改。

## 2. 参数分化

- [x] 2.1 `test_neg_profile_passes_overrides_to_retriever`（捕获桩记录实参）。实现前红在断言 `top_k 未分化: {'top_k': None, 'score_threshold': None}`。实现后：主检索路（投机 + 原问）实参 10/0.05；**断言只打主检索路**——关键词兜底路（p4.2d）与重试路（p4.6）按设计保持默认参数，不在断言范围。
- [x] 2.2 `test_default_profile_unchanged`。default 问句捕获实参 `top_k=None` / `score_threshold=None`（未传覆盖参）；落库 threshold=0.1 / top1=0.0728 与基线一致——普通问句行为零变化。
- [x] 2.3 下沉到 **retriever 层真实代码路径**测试（module20「构造禁用后注入打桩器」惯例）：带 `score_threshold=0.05` → `rerank.effective_top_k=5` / `effective_threshold=0.05`；不带 → 全局热读 0.1。踩坑：参数记录写在「本次调用的轨迹」里——**断言前先核载体**，测试没传 `trace_out` 时注入代码根本不执行（假红之一种）。打桩重排器返回必须是 (Document, score) 二元组（module26 同款），返回裸 Document 会挂 `_rank` 解包。
- [x] 2.4 变异：`retrieve_kwargs = {}` 删掉分化分支 → 2.1 红 `top_k 未分化: None == 10`；恢复后 grep 确认零残留，双文件 5+19 passed。
- [ ] 2.5 写 `test_relaxed_threshold_still_hard`。neg 问句 + 重试/检索最高分低于 0.05 → 仍 `zero_recall`（放宽不是取消判定）。天然绿 → 变异验证：把 0.05 改成 0.0（取消判定），确认变红。

## 3. 相邻片召回

前置：`retrieve()` 增加 `score_threshold` 覆盖参；`vector_store` 新增 `fetch_by_chunk_ids(ids)`；
`retriever` 包装 `get_neighbors(chunk_ids)`。

- [ ] 3.1 写 `test_neighbor_chunks_appended`。命中 `doc1:5` 一片（fixture 里 doc1 有 4/5/6 三片）→ `sources` 含 `doc1:4` 与 `doc1:6` 且 metadata 带 `neighbor=True`，排在 `doc1:5` 之后；`context` 含两片正文。实现前红在断言「sources 里没有邻居」。
- [ ] 3.2 写 `test_neighbor_edge_and_dedupe`。命中 `doc1:0`（首片，无前邻居）不越界；`doc1:4` 与 `doc1:5` 同时命中时不重复追加。
- [ ] 3.3 写 `test_no_neighbor_on_zero_recall`。零召回轮（含重试失败）`docs_returned == 0` 且无 neighbor 标记的 sources。天然绿 → 变异验证：在零召回分支强插一条邻居文档，确认测试能抓住。
- [ ] 3.4 写 `test_neighbors_capped`。命中 3 片且每片都有两邻居 → 文档总数 ≤ 上限（命中 + 邻居 ≤ 2×SEARCH_TOP_K），超出按继承分截断。实现前红。
- [ ] 3.5 变异：注释掉邻居扩展调用，确认 3.1 / 3.4 变红；恢复。
- [ ] 3.6 全文件回归 + 手跑一轮真实问答（`make test-unit T=tests/unit/test_retrieval_param_by_intent.py` 之外，dev 链路发一条条款类问句），肉眼确认 sources 带 neighbor 标记且顺序正确。

## 4. 验收（非单元测试，按顺序跑并读输出）

- [ ] 4.1 `make eval-retrieval`：recall@5 ≥ 0.87 且 **≥ 0.9086（p4.6 基线）**；下钻 term / paraphrase 不劣化；结果落盘并在迭代文档引用。
- [ ] 4.2 golden_gaps 15 题评测（`judge-gaps`，取 chunk 全文喂裁判）：`g-neg-01~04` must_include 全部达标；`g-hop-03` 允许不达标但必须在迭代文档记录为已知缺口（多跳另行立项）。
- [ ] 4.3 `make golden-gate`：五项全过。
- [ ] 4.4 `make test-sandbox`：失败模块清单不新增（对照基线跑法见 AGENTS.md）。

## Workflow follow-up

- 评测对照：放宽只允许 neg 类涨，**不允许 term / paraphrase / numbered 跌**——跌了就是词表过宽，收词表而不是调阈值。
- 全部完成后：归档 change → 五件事（迭代文档 / RELEASES / CHANGELOG / `.env PROJECT_VERSION=4.1.0-p4.7` / PLAN-4.1.0 ④1 或新行）→ tag `v4.1.0-p4.7`（打 tag = 部署，等用户确认）。
- `test_stream_persists_same_retry_fields` 等 p4.6 的 19 条用例**必须保持全绿**（本变更不得破坏 retry 行为）。
