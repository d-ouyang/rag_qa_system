# Design

## Context

见 `proposal.md` 的 Why。行为以 `specs/zero-recall-retry/spec.md` 为准。

现状：`RAGChain._prepare_parallel` 在返回前已经做过极性补检索、指代严格改写和问句尾部归一重查。文档仍为空时，`query` 与 `stream` 共用 `resolve_decision`，得到 `zero_recall`。`qa_trace` 一轮一行，镜像表由 `_TRACE_KEYS` 显式抄列，最新迁移是 `0014_qa_trace_usage`。尾部归一只在命中时替换轨迹；未命中时仍留着第一次的最高分。

## Goals / Non-Goals

**Goals:**

- 重试只写在 `_prepare_parallel` 的末尾，同步和流式走同一处。
- 资格、阈值和「只一条问句」由这一处判断；`resolve_decision` 的签名与五个终态保持不动。
- 重试前最高分与重试问句进 `turn_meta.qa_trace`，并经迁移进入镜像表。

**Non-Goals:**

- 不新增流程节点，不改溯源图的边。
- 不调整 `RETRIEVAL_HYBRID`、`QUERY_REWRITE`、`QUERY_HYDE`。
- 不在聊天话术里出现「重试」。

## Decisions

### 1. 挂在准备阶段的最后，而不是两个调用点各写一遍

尾部归一判定为不改写、文档仍为空、且轨迹有 `top1_before_filter` 时才进入。个人业务数据与代办沿用现在选择零召回话术的同一组正则，命中则跳过。向量没有最高分也跳过。

备选是在 `query` 和 `stream` 里各包一层。两处会再次漂移，而这正是 `resolve_decision` 被抽出来的原因。

### 2. 单独要一条问句，不复用多子查询改写

失败路径上向现有对话模型要一条检索问句。得到空串、与原问相同，或调用失败，则不检索，`retry_query` 留空，请求仍按零召回返回。得到不同问句后只调用一次现有 `retrieve`，阈值仍是 `RAGRetriever._effective_threshold`，不传入更低的覆盖值。检索抛错则留下这条 `retry_query` 和重试前最高分，文档保持为空，不把异常返回给用户。

备选是打开 `QUERY_REWRITE` 或调用 `rewrite_to_sub_queries`。前者改变未失败的主路径；后者会拆出多条查询，与「只一条问句」冲突。降阈值不在备选之内。

### 3. 最后一次检索占领现有分数字段

执行重试后，用该次轨迹覆盖 `candidates`、`threshold`、`top1_before_filter`、`docs_returned`。重试前的最高分只写入 `retry_top1_before`，问句写入 `retry_query`。未重试时这两列为空，包括缓存命中、闲聊和既有尾部归一。

备选是再存一整份第一次候选清单。规格只要求留下重试前最高分；多一份 JSON 会让「哪次进了回答」再次分叉。

### 4. 两列空值镜像，旧行不必回填

新增可空列 `retry_query`（文本）和 `retry_top1_before`（双精度）。`core/schema.py` 与迁移注释使用同一句。`_TRACE_KEYS` 和两条轨迹构建（普通轮、缓存轮）都带上这两个键，未发生时写 `None`。`describe()` 已经整行透出，溯源详情因此能读到；溯源页只加两行文字，`flow_path` 不增节点。聊天页不读这两列。

## Risks / Trade-offs

- [失败路径多一次模型调用，延迟上升，余额不足时返回 402] → 最多一次，且只在窄资格上发生；模型或检索失败则退回零召回，不另报错。
- [改写后的问句可能把库外题抬过原阈值，abstain 基线 0.9091，再错 1 题就低于门禁 0.9] → 不重试无最高分的轮次，也不降低阈值。发布前用 `make eval-retrieval` 与 `make golden-gate` 核对，库内误拒不得升高。
- [失败的重试会盖掉第一次的候选清单，排查时只剩一个最高分] → `retry_top1_before` 保留这个数。规格没有要求保留两份候选。
- [个人数据 / 代办正则误伤，少了一次本来有用的重试] → 与现有话术分支用同一判断，避免「话术说去查 OA、检索却又去找制度」。

## Migration Plan

1. 增加迁移 `0015`，只加可空列。降级时删除这两列。
2. 先迁移，再启动同时包含写入与读取的后端。旧行两列为 `NULL`，表示未重试。
3. 溯源页随后端发布。旧前端忽略未知字段，不阻断详情。
4. 效果不在单元测试里打分。发布判断使用 golden 门禁：recall@5 基线 0.9086（门禁 0.87），abstain 基线 0.9091（门禁 0.9）。

## Open Questions

改写提示词的措辞留到实现时写。规格只约束它产出一条与原问不同的问句，不约束用词。
