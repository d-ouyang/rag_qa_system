# 企业私有知识问答

员工就公司制度与业务规定提问时，要分清「没有文档可生成」和「已经生成、但依据没站住」。下面四个词只服务这个区分。

## 没有文档可生成

**零召回**:
一轮问答在检索和兜底都结束之后，仍然没有任何文档可送进生成。

触发条件：`qa_flow.resolve_decision`（`core/qa_flow.py` 139–140 行）。检索准备存在（`prepared_present`）且兜底后的文档数 `docs_count <= 0`，返回 `zero_recall`。同步短路在 `RAGChain.query`（`core/rag_chain.py` 1971–1979 行），流式短路在 `RAGChain.stream`（同文件 2223–2231 行）：不调用生成模型，答复来自 `_no_context_answer`（同文件 519 行起）。

用户能看到什么：聊天正文是三段固定话之一（个人业务数据、代办操作、或「公司知识库里没有找到和这个问题相关的内容」），引用区不出现（`frontend/src/components/MessageBubble.vue` 405 行，`sources` 为空才不渲染）。聊天页不展示 `decision`。落库 `qa_trace.decision = zero_recall`，`rejected = true`（`core/rag_chain.py` 1168 行）。管理员溯源节点写「零召回拒答」（`core/qa_flow.py` 92 行，`admin-console/src/views/TracesView.vue` 405 行），图例红点写「拒答」。

能不能和相邻词同时成立：与 **拒答** 始终同时成立，二者是同一终态的两个名字。与 **阈值不过** 可以同时成立，也可以单独成立——向量没有打出重排分时只有 **零召回**。与 **依据未确认** 不能同时成立。

明确不包含什么：闲聊（`prepared` 为空，`decision = chitchat`）、缓存命中、QA 直击、兜底后又找回文档并生成的轮次（终态 `rag_qa`）、至少一条候选留在上下文里的轮次。也不包含「制度未写明」、额度拦截（HTTP 429）、越权拦截（HTTP 403）。日志里的「极性问句补充检索失败」「问句形态关键词兜底检索失败」只表示那一路异常被忽略，不改变本词。

**阈值不过**:
**零召回** 的一种原因：候选打过重排分，但没有一条达到生效阈值，兜底之后文档数仍是 0。

触发条件：没有单独的终态函数。低分候选在 `CrossEncoderReranker.rerank`（`core/retriever.py` 263–267 行）和 `SiliconFlowReranker.rerank`（同文件 421–425 行）被丢掉，条件是 `score >= score_threshold` 才保留。生效阈值来自 `RAGRetriever._effective_threshold`（同文件 572–577 行）：热开关 `rerank_score_threshold`，`0` 表示关闭过滤；代码默认 `0.1`（`config/settings.py` 102 行）。一轮要算本词，还得同时满足：兜底之后 `resolve_decision` 仍返回 `zero_recall`，且最终轨迹里 `top1_before_filter` 有分数、候选的 `passed_threshold` 全为 false（`_rerank_trace`，`core/retriever.py` 115–123 行）。

用户能看到什么：主气泡与 **零召回** 相同。检索详情里能看到过滤前 top1、距阈值的差距，以及全部未过阈值的候选。落库 `decision` 仍是 `zero_recall`，`rejected = true`，并带有 `top1_before_filter`、`threshold`、`filtered_count`。溯源图「阈值过滤 → 零召回」的边写着「全部低于阈值」（`TracesView.vue` 333 行）；这条边是所有 **零召回** 的路径模板，向量没召回时也会走过，不能单靠边标签认定本词。

能不能和相邻词同时成立：成立时 **零召回** 与 **拒答** 一并成立。不能单独成立。与 **依据未确认** 不能同时成立。

明确不包含什么：没有重排分的 **零召回**（向量为空，或重排关闭导致轨迹 `rerank` 为 `None`，见 `RAGRetriever._rank`，`core/retriever.py` 862–874 行）。部分候选被滤掉、至少一条留下并生成了答案。第一轮被滤光、关键词兜底又命中因而终态变成 `rag_qa` 的轮次。低置信（最高分落在 0.25–0.35）是另一枚徽章，已经过了默认阈值。

**拒答**:
**零召回** 在用户侧和落库布尔上的名字。

触发条件：没有第二套判断。`rejected` 由 `decision == "zero_recall"` 派生（`core/rag_chain.py` 1168 行）。日志口吻是「拒答 | 原因=检索为空」（同文件 1014–1018 行）。

用户能看到什么：与 **零召回** 相同的固定话、空引用、`decision = zero_recall`、`rejected = true`。管理员图例把这个终态画成红点「拒答」（`TracesView.vue` 611 行）。

能不能和相邻词同时成立：与 **零召回** 始终同时成立，不存在只成立一边的轮次。**阈值不过** 成立时本词一并成立。与 **依据未确认** 不能同时成立。

明确不包含什么：「制度未写明」——已经有文档、`decision = rag_qa` 时，模型整段写出「根据现有制度未查到相关规定」（`_REFUSAL_ONLY_RE`，`core/rag_chain.py` 762–767 行）。这种轮次 `rejected = false`，引用可以非空。额度拦截（HTTP 429）和越权拦截（HTTP 403）没有 `decision`。闲聊也不算。

## 已经生成

**依据未确认**:
已经按检索结果生成了答案，但至少一处论断没有资料支撑。

触发条件：只发生在 `decision == "rag_qa"`。热开关 `groundedness_check` 打开时调用 `check_groundedness`（`core/groundedness.py` 154 行；同步 `core/rag_chain.py` 2022–2038 行，流式同文件 2279–2296 行）。判官列出未支撑论断时把 `grounded` 写成 `false`（`core/groundedness.py` 201–205 行）。答案匹配「依据：未查到」时，`answer_admits_no_basis`（同文件 119–121 行）强制 `grounded = false`（`core/rag_chain.py` 2043–2047 行，流式 2305–2308 行）。`decision` 保持 `rag_qa`。

用户能看到什么：原答案保留，末尾追加「请勿采信」更正块（`append_groundedness_correction`，`core/groundedness.py` 124 行起）。徽章为「⚠️ 依据未确认」（`MessageBubble.vue` 566–570 行，`grounded === false`）。落库 `decision = rag_qa`，`rejected = false`，`qa_trace.grounded = false`，`unsupported` 为未支撑论断列表。引用可以非空。

能不能和相邻词同时成立：与 **零召回**、**拒答**、**阈值不过** 都不能同时成立。固定拒答话术不含「依据：未查到」，强制规则也不会把 **零召回** 标成本词。低置信徽章可以同轮出现。

明确不包含什么：`grounded = null`（校验关闭、判官调用失败或输出无法解析）是未判定，前端不挂这枚徽章。低置信本身不是本词。知识库冲突提示是另一块警告。
