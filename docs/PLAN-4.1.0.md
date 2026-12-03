# PLAN — rag-qa-system v4.1.0（Harness 契约对齐）

> 立项 2026-11-15 · 主线参考：工作区根《迭代计划-harness工程化-office2.2.0-rag4.1.0.md》§3
> 定位：RAG 是**带治理的固定管线**——E 层（Agent Loop / durable execution）不做；
> 力气花在：工具契约化、计量外移、事件流统一、评测门禁。
> 分支：`feature/4.1.0-contract` · 版本号 `4.1.0-pN.M`（老 tag 永不重打）

## Phase ①：检索工具契约化（p1.x）

| # | 步骤 | 状态 |
|---|---|---|
| ①1a | ToolSpec 契约 + RagToolRegistry + 集中批注（含 chunk_rebuild 高危标记） | ✅ **p1.0** |
| ①1b | 调用点收编：rag_chain/api 三路由/qa_direct 共 12 处直调改为 registry 取用 | ✅ **p1.1** |
| ①1c | 判据验收：scripts/check_tool_contract.py 静态把关（exit=0） | ✅ **p1.1** |
| ①2 | 检索结果回灌规范：截断+结构化统一；上下文注入长度上限可配 | ⬜ p1.2 |

## Phase ②：计量外移 + 降级链（p2.x）

| # | 步骤 | 状态 |
|---|---|---|
| ②1 | quota 三件套判定逻辑外移 NestJS 网关（FastAPI 只留查余额/接 429） | ✅ **p2.1** |
| ②2 | API 韧性：rerank 重试 2 次 + embedding 显式 max_retries=3。**本地降级链否决**（生产无本地模型/嵌入空间不兼容——bge-m3 全量迁移列为独立决策项） | ✅ **p2.2** |
| ②3 | usage 归因：qa_trace usage 三列镜像（迁移 0014），query_id=user/session/usage 全量 | ✅ **p2.3（Phase ② 收官）** |

## Phase ③：事件流统一（p3.x）

| # | 步骤 | 状态 |
|---|---|---|
| ③1 | 事件流统一：get_trace + 六阶段时间线投影 + /admin/traces/{id}/replay（audit 投影=owner 合规上下文） | ✅ **p3.1** |

## Phase ④：评测闭环（p4.x）

| # | 步骤 | 状态 |
|---|---|---|
| ④1 | groundedness + RAGAS + QA 直击集 → golden set；**切分/Prompt/模型改动必须过回归门禁**（接入 CI） | ⬜ |
| ④2 | context budget 统一：SEGMENTS 分段注册表（retrieval/summary/memory_turns）+ summary 硬兜底接入 | ✅ **p4.2（4.1.0 收官）** |
| ④3 | **答案级语义评测**：模型当裁判（faithful 只判编造 / score 判可用性），每题 3 次取中位数；基线 4.47/0.92 | ✅ **p4.4（2026-11-24）** |
| ④4 | **零召回话术分化 + 依据校验去误报 + 知识库冲突台账**：跨文档题撞出制度冲突（15 vs 30 个工作日），补「人确认、机器提示」的机制 | ✅ **p4.5（2026-11-24）** |
| ④5 | **零召回原阈值重检索**（OpenSpec 全程第一个迭代）：有重排分的擦边零召回自动换问法重检索，qa_trace +2 列（0015）；19 用例 + Cursor 交叉 review 修 4 缺陷 | ✅ **p4.6（2026-12-02）** |
| ④6 | **检索形态分化**（golden_gaps C 阶段）：neg/clause 问句放宽检索参数（top_k 10 / 阈值 0.05），default 零变化；must_include 12→13；相邻片数据驱动裁剪 | ✅ **p4.7（2026-12-03）** |

> ④1 里的 RAGAS 不再引入，由 ④3 自研裁判替代：链路已经能跑真实问答，只差一个裁判；
> 引框架要背依赖与停更风险（RAGAS 0.4.3 后 9 个月未合 PR），收益接近零。理由见迭代文档 §4。

## 明确不做

Temporal / K8s / Langfuse 全家桶（4C4G 单机）；durable execution；重写为 dsh 插件。
协议压在 OpenAI-compatible 上，不绑厂商 SDK。

---

## ✅ 4.1.0 全部收官（2026-11-16）

九个迭代（p1.0~p4.2）全部完成于 `feature/4.1.0-contract` 分支，未部署。
部署时：含迁移 0014（qa_trace usage 三列）；tag 前必跑 `make golden-gate`；
gate_baseline.json 为检索质量门禁基线（改切分/Prompt/模型必跑）。
