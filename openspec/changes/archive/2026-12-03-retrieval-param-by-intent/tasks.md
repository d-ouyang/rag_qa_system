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

## 3. （已裁剪）相邻片召回

> 2026-12-02 评审决定：数据驱动裁剪。本变更只做参数分化（§1/§2/§4），
> 验收后按 golden_gaps 数据决定是否立项相邻片/父子切片（见 proposal「明确不做」）。


## 4. 验收（非单元测试，按顺序跑并读输出）

- [x] 4.1 recall@5 **0.9086**（= p4.6 基线，门禁 0.87 ✓）；hit@5 0.9677 / mrr 0.8559 持平。注：eval_retrieval 直打 retriever、绕过 _prepare_parallel——本口径验证的是「未分化路径不劣化」（分化收益看 4.2）。结果 `20261202-152944` 之后本次为 `-baseline.json`（已按分级规则入库）。
- [x] 4.2 judge-gaps 15 题（`--file golden_gaps.jsonl --tag t2-profile`，均分 4.4 / 忠实率 1.0）。**must_include 机械核对 12/15 → 13/15**：
      - ✅ **g-hop-03 转绿**（clause 放宽命中手续+时限两信息）——多跳题被参数分化救回一题（预期外收益）；
      - ✗ g-neg-01 / g-neg-02 仍缺「跨年」→ 深挖后**根因在生成侧，不在检索侧**：含「跨年票据原则上不予报销」的片 818:0 以 **0.8919** 最高分召回（任何阈值/词表都会过），模型答「虚构事项、虚开票据」漏了第四条报销时效——**参数分化与相邻片都救不了，转生成侧问题清单**（answer-quality 迭代方向：列举类问题要求覆盖全部不适用情形）；
      - 词表缺口顺带发现：「不予」「明令禁止」不在 neg 词表（g-neg-01/03 形态 default）——但 g-neg-01 检索已无问题，补词表收益待观察，暂不动（保守原则）。
- [x] 4.3 golden-gate 五项全过（recall@5 0.9086≥0.87 / hit@5 0.9677≥0.96 / mrr 0.8559≥0.82 / abstain 0.9091≥0.9）。
- [x] 4.4 test-sandbox：15 通过 / 0 失败；失败模块清单 = module8/9/10/11/12_audit/24/25/26，**与基线完全一致，零新增**。

## Workflow follow-up

- 评测对照：放宽只允许 neg 类涨，**不允许 term / paraphrase / numbered 跌**——跌了就是词表过宽，收词表而不是调阈值。
- 全部完成后：归档 change → 五件事（迭代文档 / RELEASES / CHANGELOG / `.env PROJECT_VERSION=4.1.0-p4.7` / PLAN-4.1.0 ④1 或新行）→ tag `v4.1.0-p4.7`（打 tag = 部署，等用户确认）。
- `test_stream_persists_same_retry_fields` 等 p4.6 的 19 条用例**必须保持全绿**（本变更不得破坏 retry 行为）。


## T4 总裁决（2026-12-02）

**参数分化验收通过，保留**：①唯一的确定性判据 must_include 12→13，零退化；②hop-03 预期外转绿；
③42 题口径与沙箱均零新增失败。**数据也回答了 follow-up 选型**：「上下文破碎」（命中对了片但内容在
隔壁）在本轮评测中**没有出现**——g-neg-01/02 的失败根因是生成侧（片 0.89 召回、答案漏写），
相邻片与父子切片的立项证据不存在，维持裁剪。剩余两条 neg 失败转 answer-quality 方向。
