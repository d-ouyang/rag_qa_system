# Tasks

测试都写在 `tests/unit/test_retry_on_low_recall.py`。1.1 删掉现有跳过的 `test_placeholder`。断言只看 `decision`、响应里的 `answer` / `sources`，以及 `qa_trace` 的 `retry_query`、`retry_top1_before`、`top1_before_filter`、`threshold`、`rejected`、`docs_returned`。

**本文件所有未勾选任务的执行方式（不是"先跑命令"）：**
1. 先写用例（只写断言，不写实现），再跑。跑一个还不存在的用例得到 `no tests ran` / collection error，属**假红**，不计。
2. 红灯必须红在**断言**。红在 ImportError / AttributeError / 拼写错误 / KeyError（取值用了 `[]` 而非 `.get()`）都不算，先修测试到断言。
3. 写完天然就绿（反向用例，或实现已覆盖）→ 改做**变异验证**，并按 1.3 的格式记三行：改动前 passed / 变异后 failed（断言原文 + 行号）/ 恢复后 passed。
4. 每条完成后立刻勾选，不要批量勾。

## 1. 谁会重试

> ⚠️ 1.3 / 1.4 / 1.5 是反向用例（锁定「不该发生什么」）。1.1 的资格判断写完后，它们**天然会绿**，所以验收方式不是「先红」而是「变异验证」。
> 这三条的问句必须同时满足两个前提：`_keyword_fallback_query(q) is None`（剥词不改写）+ 对应正则命中。
> 换问句、改剥词正则或改正则之后，先确认它仍绿，再做变异验证；**变异后仍绿 = 这条测试已经失效**，要重写或删掉。

- [x] 1.1 为「怎么申请报销」且主检索有最高分、过滤后没有文档，增加 `test_retry_query_when_score_present_and_tail_unchanged`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_retry_query_when_score_present_and_tail_unchanged`，看到 `retry_query` 缺失而失败；再让落库问句与原问不同，且 `retry_top1_before` 等于重试前最高分。
- [x] 1.2 增加 `test_no_retry_without_top_score`。先跑 `make test-unit T=tests/unit/test_retry_on_low_recall.py::test_no_retry_without_top_score`，看到轨迹没有 `retry_query` 键而失败；再让没有重排最高分时 `decision` 为 `zero_recall`，且 `retry_query` 与 `retry_top1_before` 都存在并为 `None`。
- [x] 1.3 `test_no_second_retry_after_tail_normalization` 因 1.1 资格判断已覆盖而直接通过；用变异验证证明它锁得住回归。临时去掉 `_prepare_parallel` 里「`_keyword_fallback_query(question) is None`」这一条（尾部归一改过问句的也去重试）后，`make test-unit T=tests/unit/test_retry_on_low_recall.py::test_no_second_retry_after_tail_normalization` 失败：`AssertionError: assert '年假规定' is None`（`tests/unit/test_retry_on_low_recall.py:117`）。恢复该行后重跑，1 passed。
- [x] 1.4 `test_no_retry_for_personal_data` 问句「我的年假余额」。因 1.1 资格判断已覆盖而直接通过。变异：临时删掉 `not _PERSONAL_DATA_RE.search(question or "")`。改动前 1 passed in 1.12s；变异后失败：`AssertionError: assert '年假余额查询' is None`（`tests/unit/test_retry_on_low_recall.py:127`），1 failed in 1.08s；恢复该行后 1 passed in 1.01s。
- [x] 1.5 `test_no_retry_for_action_request` 问句「给我订一张机票」。因 1.1 资格判断已覆盖而直接通过。变异：临时删掉 `not _ACTION_REQUEST_RE.search(question or "")`。改动前 1 passed in 1.11s；变异后失败：`AssertionError: assert '机票预订流程' is None`（`tests/unit/test_retry_on_low_recall.py:137`），1 failed in 1.21s；恢复该行后 1 passed in 1.04s。

## 2. 问句与阈值

- [x] 2.1 `test_below_threshold_retry_stays_zero_recall`。实现前先红：低分文档被送进回答，`assert 'rag_qa' == 'zero_recall'`（`tests/unit/test_retry_on_low_recall.py:187`）。补上沿用原阈值后，改动前 1 passed in 1.07s。变异：把重试使用的 `retry_threshold` 临时改成 `0`。变异后失败：同样是 `assert 'rag_qa' == 'zero_recall'`（同一行），1 failed in 1.21s。恢复为 `rerank.get("threshold")` 后 1 passed in 1.08s。
- [x] 2.2 `test_same_query_does_not_retry`。问句相同则不重试，1.1 已覆盖，写完直接通过。变异：临时去掉 `_low_recall_retry_query` 里「与原问相同则返回 None」。改动前 1 passed in 1.08s。变异后失败：`AssertionError: assert '怎么申请报销' is None`（`tests/unit/test_retry_on_low_recall.py:161`），1 failed in 1.01s。恢复该分支后 1 passed in 1.00s。
- [x] 2.3 `test_retry_query_is_a_single_string`。失败路径已经把首行写入 `retry_query`，`isinstance` 没有先红。改动前 1 passed in 1.13s。变异：`_low_recall_retry_query` 改为 `return text`（整段多行）。变异后失败：`AssertionError: assert '\n' not in '报销申请规定\n请查制度原文'`（`tests/unit/test_retry_on_low_recall.py:240`），1 failed in 1.10s。恢复为 `return line` 后 1 passed in 1.03s。

## 3. 终态与话术

- [x] 3.1 `test_failed_retry_keeps_no_context_answer`。原定「retry_query 缺失」已失效；`rejected` 是 `decision == "zero_recall"` 的派生值。写完直接通过。改动前 1 passed in 1.20s。变异：有 `retry_query` 时在 `_no_context_answer` 后追加「我换了个问法重试，仍未找到依据」。变异后失败：`AssertionError: assert ('重试' not in answer and retry_query not in answer)`（`tests/unit/test_retry_on_low_recall.py:285`），1 failed in 1.21s。恢复后 1 passed in 1.02s。
- [x] 3.2 `test_successful_retry_is_rag_qa`。`docs = retried` 已把文档换上，写完直接通过。改动前 1 passed in 1.13s。变异：去掉 `if retried:` 里的 `docs = retried`。变异后失败：`AssertionError: assert 'zero_recall' == 'rag_qa'`（`tests/unit/test_retry_on_low_recall.py:323`），1 failed in 1.09s。恢复该赋值后 1 passed in 1.08s。

## 4. 一条轨迹

> ⚠️ **执行顺序**：4.1 → 4.2 →（跳到第 5 节做完 5.1/5.2/5.3）→ 最后回来做 **4.3**。
> 4.3 要读回落库的 retry 字段，而写入侧受 `_TRACE_KEYS` 过滤、读取侧依赖表列存在；5.x 没做完，4.3 会红在"列不存在"而不是它自己的断言，红点不唯一。

- [x] 4.1 `test_failed_retry_keeps_one_trace_row`。两个最高分本来就分开保存，写完直接通过。改动前 1 passed in 1.06s。变异：`retry_top1_before = top1` 改为 `retry_top1_before = retry_top`。变异后失败：`AssertionError: assert 0.05 != 0.05`（`tests/unit/test_retry_on_low_recall.py:368`），1 failed in 1.07s。恢复为 `retry_top1_before = top1` 后 1 passed in 1.08s。
- [x] 4.2 `test_stream_persists_same_retry_fields`。两个最高分本来就同源（`_build_qa_trace` 是唯一构建点，同步 `:2138` / 流式 `:2417` 共用），写完直接通过。改动前 1 passed in 1.58s。变异：流式落库前（`:2439`）临时 `exchange_meta["qa_trace"]["retry_query"] = None`。变异后失败：`AssertionError: retry_query — assert '报销申请规定' == None`（`tests/unit/test_retry_on_low_recall.py:422`），1 failed in 1.48s。恢复该行后重跑，全文件 12 passed in 1.60s。
- [x] 4.3 `test_trace_detail_has_retry_fields_and_existing_terminal`。排在 5.x 后执行。写完直接通过（5.1/5.2/5.3 已落）。变异：`_TRACE_KEYS` 临时删掉 `retry_query`，变异后失败：`AssertionError: assert None == '报销申请规定'`（`tests/unit/test_retry_on_low_recall.py:465`），1 failed in 1.51s。恢复后全文件 15 passed in 2.02s。
      脚手架教训（记录，供后续 change 参考）：读侧测试不能手写最小 DDL——`get_trace` 按**元数据全列** select，手写 DDL 必缺列（`no such column: intent_source`）；改用「按元数据通用类型镜像建表」。另：sqlite 只对 `INTEGER PRIMARY KEY` 自增，镜像 `id`（BigInteger）须特判成 Integer。变异恢复时的字符串替换曾静默失败（模式不匹配）——**变异后必须 grep 确认恢复**，不能只看替换函数返回。
      红点：`get_trace` 用 `sa.select(qa_trace_table)` 全列取（`core/qa_trace_repo.py:213`），列不存在就取不到；写入侧 `record()` 只按 `_TRACE_KEYS` 过滤（`:85`），键不在就不写。所以 5.1/5.2/5.3 完成前，这条必然红在"字段读不回"，而不是它自己想要的断言。
      执行提示：
      1. 断言：溯源详情含 `retry_query` 与 `retry_top1_before`；`decision` ∈ {`zero_recall`, `rag_qa`}。
      2. 5.x 完成后跑，预期天然绿（列已在、键已写）。变异：从 `_TRACE_KEYS` 里临时删掉 `retry_query`，确认读不回而变红；恢复。
      3. 记三行 + 勾选。

## 5. 落库结构

> 本项目没有 `init.sql` 镜像，结构真相源是 `core/schema.py` 的 `qa_trace_table` + `alembic/versions/`，两者必须同步。

- [x] 5.1 `test_trace_keys_carry_retry_fields`。实现前红：键不在元组（原判据成立）。与 5.2 同一批实现（未单独停留），加键后 2 passed。
- [x] 5.2 `test_schema_has_retry_columns`。实现前红：表无两列。加 `retry_query`（`sa.Text()`，可空）/ `retry_top1_before`（`mysql.DOUBLE()`，可空），列注释与 0015 迁移逐字相同；实现后与 5.1 合跑 2 passed。
- [x] 5.3 迁移 `alembic/versions/0015_qa_trace_retry.py`（down_revision=0014）。往返实测：
      `make db-current` 0014 → `db-upgrade` → 0015(head) → `db-downgrade` → 0014 → `db-upgrade` → 0015(head)。
      抽查旧行 id 859/860/861：`retry_query` / `retry_top1_before` 均为 NULL。✓

## Workflow follow-up

- 发布判断另跑 `make eval-retrieval` 与 `make golden-gate`，并读完输出。recall@5 基线 0.9086（门禁 0.87），abstain 基线 0.9091（门禁 0.9）。这不是一条先红后绿的单元测试。
- 实现与核对完成后，再归档本 change。


## Review 修复（b2c0ee0 之后的 Cursor review，2026-12-02）

四条 retry 分支缺陷全部按 TDD 修复（4 条红测试先行，`tests/unit/test_retry_on_low_recall.py:419-533`）：

- [x] R1 阈值口径（review ①）：主检索轨迹里 threshold 为 None/0（热开关折叠）时，重试结果没经过任何
      阈值判定却整段跳过丢弃判定 → 改为 `threshold_bar is None → retried=[]`。
      测试 `test_retry_without_threshold_bar_discards_retry`。
      （首版用例把 threshold=None 造在重试那一路——实现里 retry_threshold 读主检索轨迹，该场景不存在，
      已按 review 原意修正场景。）
- [x] R2 最高分 0.0 误放行（review ②）：复合检索 best_top1 初始 0.0，`is not None` 误判"有最高分" →
      资格判断改为 `float(top1) > 0`。测试 `test_zero_top1_does_not_retry`。
- [x] R3 半成品 retry_trace 污染主轨迹（review ③）：检索中途抛异常时 retry_trace 只有 hybrid 没有 rerank，
      `elif retry_trace` 会把主轨迹的 top1_before_filter/threshold 一起换丢 → 加 `retry_ok` 标记，
      异常路径不再换轨迹。测试 `test_retry_retrieval_error_keeps_main_trace`。
- [x] R4 float() 在检索 try 外（review ④）：最高分非数字时 ValueError 逃出 `_prepare_parallel`，
      整轮不落固定拒答 → 类型清洗独立 try，降级为"无法判定 → 丢弃"。测试 `test_retry_top_non_numeric_keeps_zero_recall`。
- [x] R5 注释对齐（review ②2.1）：`_TRACE_KEYS` 行注释与列注释统一为「重试前的问句 / 最高分，未重试为 NULL」。

测试强化（review ③测试节）：

- `test_retry_query_when_score_present_and_tail_unchanged`：原问与 "*" 原给同一份 rerank，
  `retry_top1_before` 断言锁不住——改为 "*" 给 0.05，断言两路分数各归各位。
- 4.1 的 `assert trace is rows[0].get("qa_trace")`（对象 identity）改为四字段相等——
  identity 对深拷贝重构会误红。

保留不改（review ③5.1/5.2 冗余之辨）：`test_trace_keys_carry_retry_fields`（锁写入门槛）
与 `test_trace_detail_has_retry_fields_and_existing_terminal`（锁读写回环）变异点相同
但层次不同——一个是"允许写"，一个是"写了能读回"，二者都留。

修复后回归：`make test-unit T=tests/unit/test_retry_on_low_recall.py` **19 passed**。
双门禁重跑结果见下方 follow-up。
