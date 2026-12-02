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

- [ ] 1.1 写 `test_profile_classifier_basic`。先建 `core/retrieval_profile.py::classify(question) -> str` 骨架（恒返回 `"default"`——这样红才红在断言而非 ImportError）。跑该用例确认红在断言「否定类问句应返回 `neg`」；再补词表实现，让否定/条款/普通三类各归各位。
      问句样例（写死在测试里）：neg=`不可以跨年报销吗` / `有没有例外情况`；clause=`差旅报销的办理流程`；default=`员工使用公司账号有哪些明令禁止的行为`。
- [ ] 1.2 写 `test_profile_neg_overrides_clause`。同时命中 neg 与 clause 词表的问句返回 `neg`。天然红（1.1 实现后应直接绿）→ 变异验证：临时把 neg 判定注释掉，确认变红；恢复。
- [ ] 1.3 变异验证词表有效：临时清空 clause 词表，确认条款问句降级为 `default`（而不是恒 clause）；恢复。

## 2. 参数分化

- [ ] 2.1 写 `test_neg_profile_passes_overrides_to_retriever`。monkeypatch 捕获 `retriever.retrieve` 的实参：neg 问句 → `top_k=10` 且 `score_threshold=0.05`。实现前红在断言「实参仍是 5 / 0.1 或未传覆盖参」。
- [ ] 2.2 写 `test_default_profile_unchanged`（快照对比，防误伤）。default 问句：捕获实参 `top_k` 与阈值覆盖均为默认（5 / 未传）；落库 `decision` / `docs_returned` / `sources_count` / `top1_before_filter` / `threshold` 与改造前基线逐字段一致。
- [ ] 2.3 写 `test_profile_params_in_rerank_trace`。neg 问句 → 落库 `rerank.effective_top_k == 10`、`rerank.effective_threshold == 0.05`；default 问句 → 两字段为默认值 5 / 0.1。
- [ ] 2.4 变异：删掉形态→覆盖参的分支，确认 2.1 变红；恢复。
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
