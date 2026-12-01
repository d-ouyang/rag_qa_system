# 本仓库的代理规约

这是 rag-qa-system（企业私有知识问答）。人读 `docs/` 里的迭代文档；本文件是给代理看的短规约。

进度以当前 change 的 `openspec/changes/<name>/tasks.md` 勾选为准。汇报做到哪、还剩什么、
有哪些未修 bug 时，先读那份文件。文件里没有的项，就说没有，不要用对话记忆补上。

## 一次改动的负责人

每个阶段只留一个负责人：

- **词和决策还没定** → `grill-with-docs`（当前目录不是项目时用 `grill-me`）
- **规格、设计、任务** → OpenSpec：`/openspec-propose` 建 change，`/openspec-archive-change` 把 delta 合并进 `openspec/specs/`
- **生产代码** → `test-driven-development`：先写一条失败测试，运行并看到它因预期原因失败，再写刚好让它通过的代码，然后重构并保持全绿。写在测试之前的生产代码删掉重来
- **缺陷、测试失败、意外行为** → `systematic-debugging`：完成根因调查再改代码
- **说「完成 / 修好了 / 测试过了」之前** → `verification-before-completion`：运行验证命令，读完输出

## 同一次改动保持关闭的技能

用户没有点名时，不要启动：

- Superpowers：`brainstorming`、`writing-plans`、`executing-plans`、`subagent-driven-development`、`using-git-worktrees`、`finishing-a-development-branch`
- Matt Pocock：`tdd`、`implement`、`implement-spec`、`to-spec`、`to-tickets`

这些各自能跑完一条流水线，和上面的负责人重叠。

## 测试命令与判据（本项目特有，读代码猜不到）

```bash
# 新用例（TDD 用，pytest 风格）
make test-unit T=tests/unit/test_x.py::test_case

# 全量回归（只能在沙箱）
make test-sandbox
```

- **不要直接跑 `make test`**：`kb-guard` 会检测到本机 43 篇真实知识库并拒绝执行。这是数据保护，不是故障，不要用 `KB_GUARD_ALLOW=1` 绕过。
- **`make test-sandbox` 本来就不全绿**：`module8/9/10/11/12_audit/24/25/26` 因沙箱新库无种子数据而天然失败（见 `scripts/test_sandbox.sh` 头部「已知局限 ②」）。
  判据是「失败模块列表不新增」，**不是**「全部通过」。
- 改完要有对照：在基线提交上（`git checkout <基线 sha>`）跑同一套，比对失败模块清单。
- 涉及检索效果时，另跑 `make golden-gate`，并读过输出再下结论。

## 测试缝

实现前，delta spec 里写明从哪个公开边界观察行为。测试只打在这条边界上：

- `core/qa_flow.py` 的状态转移（terminal state 落在哪个 `decision`）
- 对外 API 响应字段
- 落库字段（`qa_trace` 的 `decision` / `grounded` / `retrieval`）

内部函数改名、日志文案变化时，测试必须仍然通过。

## 真实资源与禁区

- 嵌入 / 重排 / 裁判走硅基流动 API；余额不足返回 402。密钥只在 `.env`，不进代码、不进仓库。
- 生产库 `rag_qa`，本机 43 篇真实文档。破坏性操作（全表删除、collection 重建）只允许作用于沙箱。
- `core/kb_acl.py` 是权限唯一判定处，`core/quota_policy.py` 是额度唯一判定处；不要在别处再写一份。
- `backend/app/skills/`（office 项目）与本仓库无关；本仓库的 Skill 层零引用，未经确认不要动。

## 版本纪律

- tag 形如 `vX.Y.Z-pN.M`，**旧 tag 永不重打**。
- 打 tag 前必须跑 `make golden-gate` 并读过输出。
- 一次迭代五件事：迭代文档 / `docs/RELEASES.md` / `docs/CHANGELOG.md` / `config/_runtime_version.txt`（自动生成）/ `docs/PLAN-*.md`。

## 完成的定义

可观察行为的改动，同时满足下面四条才算完成：

1. `openspec/changes/<name>/tasks.md` 里的任务已勾完。
2. 相关测试命令的输出已读过，结果为通过；沙箱全量按「失败清单不新增」判定。
3. delta spec 已归档进 `openspec/specs/`。
4. 改动在一个只含这次 change 的 git 分支上。
