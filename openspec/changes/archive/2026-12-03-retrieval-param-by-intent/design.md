# Design

## 现状锚点（写任务前核实过的事实）

| 事实 | 位置 |
| --- | --- |
| 全局参数：`SEARCH_TOP_K = 5`、候选池倍数、`RERANK_SCORE_THRESHOLD = 0.1` | `config/settings.py:87-102` |
| `retrieve()` 已有 `top_k` 入参；**没有** `score_threshold` 入参（阈值在内部读全局） | `core/retriever.py:667` |
| 重排器只在 `score_threshold is not None` 时按 `score >= threshold` 过滤 | `core/retriever.py:263 / :421` |
| `chunk_id = "<doc_id>:<chunk_index>"`，解析函数已存在 | `core/vector_store.py:95 chunk_id_of_metadata` |
| `trace["rerank"]` 是 JSON 列内容，加字段免迁移 | `core/rag_chain.py:1720` 附近 |
| Intent 七类（knowledge_query / operation_guide / policy_consult / …） | `core/intent_router.py:65-80` |

## 关键决策

### D1 形态分类用确定性正则，不用模型、不复用七类 Intent

golden_gaps 的发现是**问句形态**（否定/例外、条款/流程），与 intent_router 的七类意图不一一对应
（一个"政策咨询"问句既可能是否定类也可能是普通类）。用正则的理由与 p4.5 话术分化相同：
**兜底和参数必须稳定可测**——同一个问句今天放宽明天不放宽，评测没法做归因。
词表从最保守开始（放错的代价是引入噪声文档，比漏放宽更难收拾）。

初始词表（实现时可调，调整必须回跑 15 题 + 42 题）：

- `neg`：`不可以|不能|无法|是否(可以|能够|允许)|有没有(例外|可能)|禁止|不得|超过.*(天|日|小时).*(还能|还算)`
- `clause`：`规定|制度|流程|办法|条例|第[一二三四五六七八九十\d]+条|申(请|报|办)|手续|审批`
- 命中 `neg` 优先于 `clause`（同时命中按 neg）；都不命中 → `default`。

### D2 参数覆盖的入口：retriever 增加可选覆盖参，default 不传

- `retrieve()` 增加 `score_threshold: float | None = None` 覆盖参（`None` = 读全局默认，行为不变）；
  `top_k` 入参已存在。
- 覆盖**只发生在检索调用点**（`_prepare_parallel` 组装参数时按形态传值）——执行落位是服务端策略，
  不是模型参数，模型与 API 层都接触不到（沿用 p4.6 的"执行落位由服务端决定"原则）。
- `default` 形态不传覆盖参 → 与改造前行为逐字段一致（由快照测试锁死）。

### D3 相邻片：按 chunk_id 反查，继承分数，不进重排

- 命中片的 `chunk_id` 经 `chunk_id_of_metadata` 解析出 `doc_id` / `chunk_index`；
  邻居 id = `<doc_id>:<chunk_index ± 1>`（首尾片自然越界跳过）。
- `vector_store` 新增 `fetch_by_chunk_ids(ids) -> list[Document]`（Chroma 按 id 批量 get），
  `retriever` 包装 `get_neighbors(chunk_ids)`。
- 邻居**不参与重排**：分数字段复制所依附命中片的 `rerank_score`，排序时排在该命中片之后；
  理由：邻居没经过重排器打分，给它排序位置等于伪造分数。
- 进 `context` 与 `sources`：答案可能引用邻居里的内容，不进 sources 会断引用链；
  metadata 加 `neighbor: true`，前端不改也能渲染（多一条普通引用）。
- 上限：邻居总数 ≤ `2 × 命中片数`，且文档总数 ≤ `2 × SEARCH_TOP_K`；超出按继承分截断。
- 扩展点统一挂在"过滤后命中"出口：主检索命中与重试成功的命中同样享受；
  零召回轮（无命中）自然不扩展。

### D4 可观测：记进 rerank JSON，不做 schema 迁移

`trace["rerank"]` 增加三个字段：`effective_top_k` / `effective_threshold` / `neighbor_added`（int）。
JSON 列免迁移、老数据读回为缺键（`.get()` 语义），无需回填。
理由：QA 直击与缓存命中轮没有检索参数可言，单独建列会让两轮全为 NULL，语义不如 JSON 缺键清楚。

### D5 风险与反压

| 风险 | 反压 |
| --- | --- |
| 放宽引入噪声文档进上下文 | groundedness 依据校验仍在（热开关可关但默认开）；answer 引用仍受 sources 约束 |
| 词表过宽误放行 | 词表从最保守起步；调整词表必须回跑 15 题 + 42 题对照 |
| 邻居把上下文撑大（token 成本） | 双上限（邻居数、文档总数）+ 邻居只 ±1 一层不递归 |
| 评测"放宽必然涨分"的错觉 | 验收含**不劣化**方向：term / paraphrase 下钻、42 题对照基线——放宽只允许 neg 类涨，不允许别处跌 |

## 否掉的方案

| 方案 | 否掉理由 |
| --- | --- |
| 调高 neg/clause 的阈值（原预研方向） | 实测推翻：重排后只剩 1 条过线，调高掐死召回面；正确方向是放宽 |
| 用 LLM 判形态 | 参数分化必须稳定可测；模型抖动会让同一问句两轮行为不同 |
| 相邻片参与重排 | 邻居没有独立被打分，重排等于伪造分数；继承命中片分数可追溯 |
| 邻居递归扩展（±2、±3） | 上下文膨胀失控，token 成本不可预算；±1 已覆盖切分截断的主要损失 |
| 把形态分类做成 settings 配置项开关 | 配置是全局的，形态是按问句的；开关解决不了分化，只多一个配置面 |
