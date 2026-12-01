# Tasks

测试都写在 `tests/unit/test_retry_on_low_recall.py`。1.1 删掉现有跳过的 `test_placeholder`。每条先跑对应命令，确认它因为下面写的原因失败，再写刚好让它通过的实现。断言只看 `decision`、响应里的 `answer` / `sources`，以及 `qa_trace` 的 `retry_query`、`retry_top1_before`、`top1_before_filter`、`threshold`、`rejected`、`docs_returned`。

## 1. 谁会重试

- [ ] 1.1 为「怎么申请报销」且主检索有最高分、过滤后没有文档，增加 `test_retry_query_when_score_present_and_tail_unchanged`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_retry_query_when_score_present_and_tail_unchanged`，看到 `retry_query` 缺失而失败；再让落库问句与原问不同，且 `retry_top1_before` 等于重试前最高分。
- [ ] 1.2 增加 `test_no_retry_without_top_score`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_no_retry_without_top_score`，看到轨迹没有 `retry_query` 键而失败；再让没有重排最高分时 `decision` 为 `zero_recall`，且 `retry_query` 与 `retry_top1_before` 都存在并为 `None`。
- [ ] 1.3 增加 `test_no_second_retry_after_tail_normalization`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_no_second_retry_after_tail_normalization`，看到「年假有几天？」在尾部归一重查仍无文档时 `retry_query` 键缺失而失败；再让该键为 `None`，`decision` 为 `zero_recall`。
- [ ] 1.4 增加 `test_no_retry_for_personal_data`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_no_retry_for_personal_data`，看到「我这个月报销了多少」的轨迹没有 `retry_query` 键而失败；再让 `answer` 含「你问的是个人业务数据」，`retry_query` 为 `None`，`decision` 为 `zero_recall`。
- [ ] 1.5 增加 `test_no_retry_for_action_request`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_no_retry_for_action_request`，看到「帮我订机票」的轨迹没有 `retry_query` 键而失败；再让 `answer` 含「这个我做不到」，`retry_query` 为 `None`，`decision` 为 `zero_recall`。

## 2. 问句与阈值

- [ ] 2.1 增加 `test_below_threshold_retry_stays_zero_recall`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_below_threshold_retry_stays_zero_recall`，看到重试最高分仍低于原阈值时 `retry_query` 缺失而失败；再让 `decision` 为 `zero_recall`，`docs_returned` 为 0，`threshold` 与未重试的零召回相同。
- [ ] 2.2 增加 `test_same_query_does_not_retry`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_same_query_does_not_retry`，看到无法得到不同问句时响应失败或 `retry_query` 键缺失而失败；再让响应成功，`decision` 为 `zero_recall`，`retry_query` 为 `None`。
- [ ] 2.3 增加 `test_retry_query_is_a_single_string`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_retry_query_is_a_single_string`，看到重试后仍无文档时 `retry_query` 不是一条字符串而失败；再让它恰好是一条字符串。

## 3. 终态与话术

- [ ] 3.1 增加 `test_failed_retry_keeps_no_context_answer`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_failed_retry_keeps_no_context_answer`，看到重试失败时 `retry_query` 缺失而失败；再让 `answer` 含「公司知识库里没有找到和这个问题相关的内容」且不含「重试」，`decision` 为 `zero_recall`，`rejected` 为 true。
- [ ] 3.2 增加 `test_successful_retry_is_rag_qa`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_successful_retry_is_rag_qa`，看到重试找回不低于阈值的文档时仍是零召回而失败；再让 `sources` 非空，`answer` 不含上述固定句，`decision` 为 `rag_qa`，`rejected` 为 false，`retry_query` 非空。

## 4. 一条轨迹

- [ ] 4.1 增加 `test_failed_retry_keeps_one_trace_row`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_failed_retry_keeps_one_trace_row`，看到失败重试没有分开保存两个最高分而失败；再让该轮只有一条轨迹，`decision` 为 `zero_recall`，`retry_top1_before` 为重试前最高分，`top1_before_filter` 为最后一次检索的最高分。
- [ ] 4.2 增加 `test_stream_persists_same_retry_fields`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_stream_persists_same_retry_fields`，看到同一问题的流式落库与同步的 `retry_query` 不一致而失败；再让两条记录的 `decision`、`retry_query`、`retry_top1_before` 相同。
- [ ] 4.3 增加 `test_trace_detail_has_retry_fields_and_existing_terminal`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_trace_detail_has_retry_fields_and_existing_terminal`，看到镜像行读不回 `retry_query` 而失败；再让溯源详情含 `retry_query` 与 `retry_top1_before`，且 `decision` 只为 `zero_recall` 或 `rag_qa`。

## 5. 落库结构

> 本项目没有 `init.sql` 镜像，结构真相源是 `core/schema.py` 的 `qa_trace_table` + `alembic/versions/`，两者必须同步。

- [ ] 5.1 增加 `test_trace_keys_carry_retry_fields`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_trace_keys_carry_retry_fields`，看到 `core/qa_trace_repo.py` 的 `_TRACE_KEYS` 不含 `retry_query` / `retry_top1_before` 而失败；再把这两个键加进元组，让它绿。纯元组断言，不连库。
- [ ] 5.2 增加 `test_schema_has_retry_columns`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_schema_has_retry_columns`，看到 `core/schema.py` 的 `qa_trace_table` 缺这两列而失败；再加 `retry_query`（`sa.Text()`，可空）与 `retry_top1_before`（`mysql.DOUBLE()`，可空），并写清注释「重试前的问句 / 最高分，未重试为 NULL」，让它绿。读的是 Table 对象，不连库。
- [ ] 5.3 写迁移 `alembic/versions/0015_qa_trace_retry.py`：只加这两列（可空），降级删两列。验收不是单元测试，按顺序跑并读输出：
      `make db-upgrade` → `make db-current`（应为 0015）→ `make db-downgrade` → `make db-current`（应回到 0014）→ `make db-upgrade`。
      确认能升能降，且旧行两列为 NULL。

## Workflow follow-up

- 发布判断另跑 `make eval-retrieval` 与 `make golden-gate`，并读完输出。recall@5 基线 0.9086（门禁 0.87），abstain 基线 0.9091（门禁 0.9）。这不是一条先红后绿的单元测试。
- 实现与核对完成后，再归档本 change。
