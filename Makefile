# 环境方案：uv 管理 Python 与依赖（conda 仅作为可选后备）
# 首次：make setup    之后：make dev（一键起三端）/ make test
# 全部命令见 `make help`。

PYTHON_VERSION ?= 3.11
UV ?= uv
VENV := .venv
PY := $(VENV)/bin/python
# 前端验收脚本要跑 node；窄 PATH 环境（沙箱）可用 `make accept-ui NODE=/abs/path/node` 覆盖
NODE ?= node
# 用变量包一层是为了让沙箱/窄 PATH 环境能通过 `make infra DOCKER=/usr/local/bin/docker` 覆盖
DOCKER ?= docker
# 全栈容器对外端口（与 docker-compose.yml 的默认值保持一致；改 .env 后这里也要改）
FRONTEND_PORT ?= 8080
GATEWAY_PORT ?= 3000

.PHONY: help setup venv sync lock api web frontend gateway admin admin-build dev stop test memory releases clean ollama \
        infra infra-check infra-logs infra-stop infra-down \
        stack-up stack-ps stack-logs stack-down stack-rebuild \
        db-upgrade db-current db-downgrade db-revision db-sql \
        worker accept accept-ui reindex reindex-apply accept-p04a accept-ui-p04b \
        smoke-session accept-12b-reverse accept-12c accept-12c-ui accept-12c-reverse \
        kb-guard kb-guard-static kb-guard-count kb-restore test-sandbox dev-test-accounts \
        dev-test-accounts-apply dev-test-accounts-reset eval-retrieval eval-answer-guard eval-stats verify-kb-extras snapshot-usage deploy \
        test-unit test-one

help:
	@echo "—— 一次性 ——"
	@echo "make setup     创建 .venv 并安装依赖"
	@echo "make dev       一键启动三件套：后端 8000 + 网关 3000 + 前端 5173（Ctrl-C 全部停止）"
	@echo "make stop      按端口停掉三件套（8000 / 3000 / 5173）"
	@echo ""
	@echo "—— 本地中间件（MySQL + Redis，Docker）——"
	@echo "make infra         起容器（mysql 3306 + redis 6379，仅绑 127.0.0.1）"
	@echo "make infra-check   看容器状态 + 两库连通性自检"
	@echo "make infra-logs    跟踪容器日志"
	@echo "make infra-stop    停容器（保留数据）"
	@echo "make infra-down    移除容器与网络（保留 volume，数据不丢）"
	@echo ""
	@echo "—— 全栈容器（P1-5b）——"
	@echo "make stack-up      起全栈（中间件 + backend/worker/gateway/frontend，会先构建镜像）"
	@echo "make stack-ps      看全栈容器状态"
	@echo "make stack-logs    跟踪全栈日志"
	@echo "make stack-down    只停四个应用容器（中间件继续跑）"
	@echo "make stack-rebuild 重建单个服务的镜像（make stack-rebuild s=backend）"
	@echo ""
	@echo "—— 数据库迁移（Alembic，P0-1）——"
	@echo "make db-upgrade    把库升到最新结构（alembic upgrade head）"
	@echo "make db-current    当前库到哪个迁移版本了"
	@echo "make db-downgrade  回退一个版本（少用；本地重建用 infra-down -v 更快）"
	@echo "make db-revision   新建一个空迁移（要传 M=\"说明\"，如 make db-revision M=\"add xxx\"）"
	@echo "make db-sql        只打印 DDL 不执行（给 DBA 审批用）"
	@echo ""
	@echo "—— 异步解析（P0-3a）——"
	@echo "make worker        启动解析 Worker（Celery，消费 Redis db1 的 rag.parse 队列）"
	@echo "                   上传接口只把任务投进队列，解析在这里真正发生；"
	@echo "                   不起它，文档会一直停在 pending"
	@echo "                   池按平台自动选（macOS solo / Linux prefork），见 worker/app.py"
	@echo "make accept        跑**验收**脚本（P0-3a 异步解析链路；不打桩；自己起/杀 worker，需先停掉别的 worker）"
	@echo "                   与 make test 的区别：test 是回归（打桩、离线可跑），accept 是真链路"
	@echo "make accept-p04a   跑**验收**脚本（P0-4a 引用反查 + 知识库重建；真跑一次重建脚本）"
	@echo "                   与 make accept 的两处前提不同：要求**没有** worker 在跑、会改动 vector_db/"
	@echo ""
	@echo "—— 前端验收（P0-3b / P0-4b）——"
	@echo "make accept-ui     跑**浏览器验收**（Playwright 驱动真 Chromium：登录 → 上传 → 轮询状态 →"
	@echo "                   终态提示 → 失败重试 → 片段抽屉 → 下载 → 删除）"
	@echo "                   前置：make infra + 四端全在（api / gateway / frontend / worker）"
	@echo "                   与 make accept 的区别：accept 走 HTTP，accept-ui 走真浏览器（验 DOM 行为）"
	@echo "make accept-ui-p04b 跑**浏览器验收**（P0-4b：登录 → 提问 → 点引用 → 展开切片全文 →"
	@echo "                   收起 / 只展开一条 / 不重复请求 / 后端说查不到时展示后端文案）"
	@echo "                   前置：make infra + 三端在跑（api / gateway / frontend）+ 知识库有已解析文档"
	@echo ""
	@echo "—— 多用户隔离验收（P2-12）——"
	@echo "make accept-12c        真HTTP + 真登录 token：两个**平级**员工各自提问，验会话互不可见、"
	@echo "                      拿对方的 session_id 读/改/删/追加全403 且内容一字未变"
	@echo "make accept-12c-ui    **真浏览器**：同一浏览器不刷新页面换账号，验 Pinia 内存有没有泄漏"
	@echo "                      （两个 context 等于两个浏览器，验不到任何东西）"
	@echo "make accept-12c-reverse 反向验证：拆掉归属守卫后断言必须转红（会临时改生产源码再还原）"
	@echo "                      ⚠️ 这三条都不进 make test：前两条要求进程已起着，reverse 要求「必须红」"
	@echo "⚠️ 这三条都会临时改 chen.jie / zhao.min 的密码（真 token 只能真登录），收尾换随机临时密码 + 强制改密"
	@echo ""
	@echo "—— 手动测试用的固定密码账号 ——"
	@echo "make dev-test-accounts          干跑：报告三个测试账号的现状（默认什么都不改）"
	@echo "make dev-test-accounts-apply    真设固定密码。你手动测之前必须先跑这个，"
	@echo "                                 否则种子脚本给的随机临时密码你根本不知道"
	@echo "make dev-test-accounts-reset    还原成种子形态（随机临时密码 + 强制改密）"
	@echo "  产出：chen.jie/DevTest2026!Aa、zhao.min/DevTest2026!Bb（role=user，只登主应用 5173）"
	@echo "        wu.jing /DevAdmin2026!Aa（role=admin，登主应用 + **管理端 5174**）"
	@echo "  ⚠️ admin/admin123 已失效（11c 起账号真相源在 MySQL，库里没有 admin 这一行）"
	@echo "  ⚠️ 5174 只接受 role=admin/hr，普通员工登进去 403 是预期行为"
	@echo "—— 检索评测（P3-3）——"
	@echo "make eval-retrieval         跑一遍检索评测（默认 tag=baseline），结果落 data/eval/results/"
	@echo "                            make eval-retrieval TAG=hybrid             换 tag 再跑"
	@echo "make eval-answer-guard      答案级 golden 守卫（禁止把线性规则改写成区间档位，跑真实链路）"
	@echo "make eval-stats             汇总最近 7 天耗时/依据校验/双路回退（ARGS=\"--days 1\"）"
	@echo "make verify-kb-extras       跑扩展资料 19 题（PDF/DOCX/XLSX）端到端校验"
	@echo "                            make eval-retrieval TAG=hybrid CMP=baseline 跑完直接出 A/B 对比"
	@echo "                            make eval-retrieval ARGS=\"--validate-only\"  只校验标注不检索"
	@echo "  ⚠️ 走线上真实检索（远程 embedding + 远程 rerank），要联网、要 Chroma 在跑；只读不改库"
	@echo "make snapshot-usage   手动跑一次月度用量快照 + 与实时聚合对账（beat 每天 04:10 自动跑同一份逻辑）"
	@echo "make deploy           一键部署：develop → main 合并并推送（冲突自动回滚不推送；先 git push origin develop）"
	@echo ""
	@echo "—— 知识库护栏（P2-12c 事故止损，**跑测试前先看这个**）——"
	@echo "make kb-guard          三道检查：① 扫全仓「无 where 的删除」② document 表非空就拒绝"
	@echo "                       ③ document.storage_path 指向的文件是否都在（抓原文件丢失）"
	@echo "make kb-guard-static   只跑 ① 静态检查（不连库）"
	@echo "make kb-guard-count    看真库「多少篇 / 多少个原文件」，跑完回归后跑它核对"
	@echo "make kb-restore        误清之后补登记 + 重灌 + 清孤儿（需先停 worker/后端）"
	@echo "make test-sandbox      在一次性库上跑回归，真数据不受影响"
	@echo "make test              回归。⚠️ 真库有知识库时会被护栏拦下；"
	@echo "                       强行跑用 KB_GUARD_ALLOW=1 make test"
	@echo ""
	@echo "  ⚠️ 手动流程全文见 docs/手动验收清单-v2.0.0.md §4.7"
	@echo ""
	@echo "—— 知识库重建（P0-4a）——"
	@echo "make reindex       干跑：报告「要补登记哪些文件 / 要重灌几篇 / 有多少孤儿切片」"
	@echo "                   一句话都不改数据。这个脚本会重灌整库，所以默认是干跑"
	@echo "make reindex-apply 真执行（补登记 → 逐文档重灌 → 清掉缺 doc_id 的遗留切片）"
	@echo "                   前置：先停掉 make worker（并发重灌会让切片翻倍）；需 MySQL + 向量库"
	@echo ""
	@echo "—— 会话冒烟 ——"
	@echo "make smoke-session 用知识库跑一轮真问答，验多轮上下文 / 引用反查 / 落库一致 / 无孤儿。"
	@echo "                   不打桩，需 make infra + make api；复核已有会话传 SESSION_ID=<id>"
	@echo ""
	@echo "—— 单独启动（想在各自终端看日志时用）——"
	@echo "make api       启动 FastAPI (8000)"
	@echo "make gateway   启动 NestJS 鉴权网关 (3000，首次需 cd gateway && npm install)"
	@echo "make frontend  启动 Vue3 前端 Vite 开发服务器 (5173)"
	@echo "make admin     启动**管理端** Vite 开发服务器 (5174，独立应用；需网关在跑)"
	@echo "make web       启动 Streamlit (8501，旧版界面)"
	@echo ""
	@echo "—— 排障与文档 ——"
	@echo "make memory    查看会话存储后端与 Redis 内存水位"
	@echo "make releases  在浏览器打开版本日志页 docs/releases.html（静态文件，不需要起服务）"
	@echo "make ollama    确认本地 Ollama 服务可用"
	@echo "make lock      重新解析锁文件"

setup: venv sync

venv:
	$(UV) venv --python $(PYTHON_VERSION) $(VENV)

sync:
	$(UV) pip sync requirements.lock.txt

lock:
	$(UV) pip compile requirements.in -o requirements.lock.txt --python-version $(PYTHON_VERSION)

api:
	$(VENV)/bin/uvicorn api.main:app --reload --port 8000

web:
	$(VENV)/bin/streamlit run frontend/app.py --server.port 8501

frontend:
	cd frontend && npm run dev

gateway:
	cd gateway && npm run start:dev

# ---------- 管理端（P2-13a）----------
# 独立前端应用 admin-console/，**不新增后端进程** —— 接口复用现有 FastAPI 的
# /api/v1/admin/*（4C4G 内存预算，见 PLAN §11.1）。
# 端口固定 127.0.0.1:5174 + strictPort（5173 是主应用）：被占用直接报错，
# 而不是悄悄换端口让人打开一个长得差不多的页面。
# ⚠️ 前置：中间件与网关在跑 —— make infra + make api + make gateway。
admin:
	cd admin-console && npm run dev

admin-build:
	cd admin-console && npm run build

# 一键起三件套。各自的日志会混在同一终端里 —— 想看清爽的分栏日志就开三个终端分别 make api / gateway / frontend。
# 这里显式记录三个 PID 再 kill，而不是用 `kill 0`（后者会连当前 shell 的进程组一起打掉）。
dev:
	@echo "启动：后端 8000 / 网关 3000 / 前端 5173    停止：Ctrl-C"
	@echo "浏览器打开 http://localhost:5173  （本地管理员 wu.jing / DevAdmin2026!Aa）"
	@echo ""
	@$(VENV)/bin/uvicorn api.main:app --reload --port 8000 & \
	 UV=$$!; \
	 ( cd gateway && npm run start:dev ) & GW=$$!; \
	 ( cd frontend && npm run dev ) & FE=$$!; \
	 trap "kill $$UV $$GW $$FE 2>/dev/null; echo ''; echo '三件套已停止'" INT TERM; \
	 wait

# 按端口停。比 `pkill -f uvicorn` 精准：不会误伤其他项目的同名进程。
stop:
	@for p in 8000 3000 5173; do \
	  pids=$$(lsof -ti :$$p 2>/dev/null); \
	  if [ -n "$$pids" ]; then kill $$pids 2>/dev/null && echo "已停止端口 $$p"; \
	  else echo "端口 $$p 本来就没在跑"; fi; \
	done

# docs/releases.html 是纯静态单文件（零依赖），不需要任何服务，直接开就行。
releases:
	@if [ "$$(uname)" = "Darwin" ]; then open docs/releases.html; \
	 else echo "请手动用浏览器打开：$(PWD)/docs/releases.html"; fi

memory:
	@$(PY) -c "import json;from core.memory_manager import get_memory_manager;print(json.dumps(get_memory_manager().memory_report(), ensure_ascii=False, indent=2))"

# 回归测试（P0-1起）----------
# ⚠️ **test 前面挂了一道知识库护栏**，这不是形式主义：
#    2026-10-07跑了一轮 make test，tests/test_module9_async_pipeline.py 里的
#    `sa_delete(document_table)`（**无 where 的全表删除**）把本机 35 篇真实
#    知识库文档的登记行全部清掉，而它们的 90 个切片还留在 Chroma 里 ——
#    于是前端出现「文档数 0 / 片段总数 90」这种自相矛盾的现象
#    （两个数字来自两个数据源），问答则一律回「根据现有资料无法回答」。
#    原文件在upload/ 里没丢，scripts/reindex.py 一次补回（实测 35/35），
#    但**不该由一次 make test 触发**。
#    护栏两道：① 静态扫全仓「无 where 的删除」 ② document 表非空就拒绝执行。
#    要在真库上跑必须显式 KB_GUARD_ALLOW=1（会打印后果）。
# 检索评测（P3-3）。跑的是线上真实检索链路：远程 embedding + 远程 rerank，
# 因此**必须** Chroma 在跑（make infra）且能联网。只读，不改任何库。
# 每个 k 档各检索一次（5/10/20），所以远程调用量 = 题数 × 3。
eval-retrieval:
	@$(PY) scripts/eval_retrieval.py \
		$(if $(TAG),--tag $(TAG),) \
		$(if $(CMP),--compare $(CMP),) \
		$(ARGS)

# 答案级 golden 守卫（生成约束，不是检索评测）：跑真实链路，答案命中 forbidden_patterns 即失败。
# 例：make eval-answer-guard；make eval-answer-guard ARGS="--id a001"
# v4.1.0-p4.1：golden set 回归门禁——切分/Prompt/模型改动必跑，不达标禁止合并/部署
golden-gate:
	@$(PY) scripts/check_golden_gate.py $(if $(RESULT),--result $(RESULT),)

eval-answer-guard:
	@$(PY) scripts/eval_answer_guard.py $(ARGS)

# 答案级语义评测（LLM 裁判）：忠实度 + 要点覆盖。跑真实链路，每题 3 次取中位数。
# 检索指标答不了「检索对了但模型编了」，这一层才答得了。
# 例：make eval-judge；make eval-judge ARGS="--id q041 --repeat 1"；
#     make eval-judge ARGS="--init-baseline --tag v4.1.0-p4.4"（首版建基线）
#     make eval-judge ARGS="--use-baseline"（按基线阈值判定，不过即退出码 1）
eval-judge:
	@$(PY) scripts/eval_judge.py $(ARGS)

# 知识库口径冲突粗筛：找出「不同文档、同一单位、数值不同、实词重合」的条款对。
# 产物是候选清单，交人工确认后登记到 data/kb_conflicts.json（登记后回答会自动提示）。
# 例：make scan-conflicts；make scan-conflicts ARGS="--unit 工作日"；
#     make scan-conflicts ARGS="--out docs/冲突候选.md"
scan-conflicts:
	@$(PY) scripts/scan_conflicts.py $(ARGS)

# 耗时/质量统计：从 chat_message.turn_meta 聚合 timings / decision / grounded / dual/fallback。
# 例：make eval-stats；make eval-stats ARGS="--days 1"
eval-stats:
	@$(PY) scripts/eval_stats.py $(ARGS)

# 扩展资料 19 题（PDF/DOCX/XLSX）端到端校验：sources 命中 + 答案关键词。
verify-kb-extras:
	@$(PY) scripts/verify_kb_extras.py $(ARGS)

# 月度用量快照（P3-6）：手动跑一次当期聚合 + 与实时聚合对账。
# 与 beat（每天 04:10）同一份逻辑；幂等，随时可重跑。
snapshot-usage:
	@$(PY) -m core.quota_snapshot

# 一键部署合并：develop → main 并推送（push main = 触发线上部署）。
# 冲突/任何失败自动回滚到合并前，不推送；详见 scripts/deploy-merge.sh 头部。
deploy:
	@bash scripts/deploy-merge.sh

# 知识库护栏与沙箱（P2-12c 事故止损）----------
kb-guard:
	@$(PY) scripts/kb_guard.py

kb-guard-static:
	@$(PY) scripts/kb_guard.py --static-only

# 只看真库当前有多少篇文档。**跑完回归后核对它没变**，
# 是发现误清最快的办法（比等问答报错快得多）。
kb-guard-count:
	@$(PY) scripts/kb_guard.py --count-only

# 误清之后的补救：补登记 upload/ 里的文件 → 重灌 → 清孤儿切片。
# ⚠️ 要停掉 worker 与后端（脚本会自己拦）。
kb-restore:
	@echo "⚠️ 这会重灌整个知识库（需先停 worker 与后端）"
	@read -p "  确认已停 worker/后端？输入 yes 继续: " a; [ "$$a" = "yes" ] || { echo "已取消"; exit 1; }
	@$(PY) scripts/reindex.py --apply

# 在一次性库上跑回归，真数据不受影响。⚠️ Chroma 未隔离
#（collection 名不是环境变量），详见 scripts/test_sandbox.sh 头部说明。
test-sandbox:
	@bash scripts/test_sandbox.sh

# —— TDD 测试入口（v4.2.0 起）——
# 新写的用例放 tests/unit/，pytest 风格；老的 tests/test_module*.py 是脚本式
# （模块级 sys.exit），由 `make test` 串行执行——两套入口分家，互不污染。
#   make test-unit                                    跑 tests/unit 全部
#   make test-unit T=tests/unit/test_x.py             跑单个文件
#   make test-unit T=tests/unit/test_x.py::test_case  跑单条用例（TDD 最常用）
T ?= tests/unit

test-unit:
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) -m pytest $(T)

# 跑单个老脚本式测试（示例：make test-one T=tests/test_module1_config.py）
test-one:
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) $(T)

test: kb-guard
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module1_config.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module2_document_loader.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_p37a_title_mode.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_p37b_mineru.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module3_vectorstore.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module4_llm_and_retriever.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module5_rag_chain_api.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module6_session_store.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_qa_cache.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module7_redis_over_tcp.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module8_mysql_session_store.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module9_async_pipeline.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module10_chunk_refs.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module11_account.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module12_admin.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module12_audit.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module12_write_acl.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module13_login.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module14_trust_boundary.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module14_expect_header.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module14d_frontend_gating.py
	EMBEDDING_BACKEND=local RERANK_BACKEND=local RETRIEVAL_HYBRID=false MINERU_ENABLED=false $(PY) tests/test_module15_session_isolation.py

# ---------- P2-12b 反向验证（**不进 make test**）----------
# 它会临时改生产源码（core/identity.py + 两个 .ts）再跑主测试看断言转红，
# 跑完还原。放进 `make test` 意味着每次回归都在动源码 ——
# 主测试一旦失败，你分不清是「回归真失败」还是「反向验证把自己改坏了」。
# 反过来也有一层理由：反向验证的价值在于「拆掉之后必须红」，
# 而 make test 的契约是「全绿」，把两件事塞进同一条命令会让判据含混。
accept-12b-reverse:
	@echo "  注意：会临时改 core/identity.py 与 gateway/src 下两个 .ts，跑完自动还原"
	@$(PY) tests/test_module14_trust_boundary_reverse.py

# ---------- P2-14d 反向验证（**不进 make test**，理由同 accept-12b-reverse）----------
# 14d 的五条反向验证**只改内存里的字符串、不落盘**，所以比 12b 那条安全得多；
# 仍然不进 make test 是为了保持同一条理由：make test 的契约是「全绿」。
accept-14d-reverse:
	@$(PY) tests/test_module14d_frontend_gating.py --reverse

# ---------- P2-12b 真链路验收（**也不进 make test**）----------
# 两条不进的理由不同，别混：
#   · accept-12b-reverse —— 它**改源码**，混进去会让「回归失败」不可分辨。
#   · accept-12b         —— 它要求后端+网关两个进程**已经起着**（真 HTTP、真 token），
#     而 make test 的契约是「离线可跑、必须永远全绿」。
# 为什么它不能省：module14 是 Python 脚本，对网关那一半（TypeScript）只能
# ① 在 Python 里等价重实现（验规则对不对）② 正扫 .ts 源码（验那份代码写着这些规则）。
# 两条都不等于「运行时真的这么跑」—— 而本仓库目前**没有 tsc 测试环节**。
# ⚠️ 它会临时改 wu.jing / chen.jie 的密码（要拿真 token 只能真登录），
#    收尾换成新随机临时密码 + 强制改密。别在这两个账号正被使用时报。
accept-12b:
	@$(PY) tests/acceptance_p2_12b.py

# ---------- P2-12c 反向验证（**不进 make test**，理由同 accept-12b-reverse）----------
# 它临时改 core/mysql_store.py / core/memory_manager.py / api/routes/qa.py
# 再跑 test_module15 看断言转红，跑完还原。
# ⚠️ 它的判据是「必须红」，与 make test 的「必须全绿」相反，绝不能混进一条命令。
accept-12c-reverse:
	@echo "  注意：会临时改 core/mysql_store.py、core/memory_manager.py、api/routes/qa.py，跑完自动还原"
	@$(PY) tests/test_module15_session_isolation_reverse.py

# ---------- P2-12c 真链路验收（**也不进 make test**，理由同 accept-12b）----------
# 要求后端 8000 + 网关 3000 **已经起着**，走真 HTTP + 真登录 token。
# ⚠️ 它会临时改 wu.jing / chen.jie 的密码，收尾换成新随机临时密码 + 强制改密。
accept-12c:
	@$(PY) tests/acceptance_p2_12c.py

# ---------- P2-12c 浏览器验收（真浏览器里登两个账号）----------
# 为什么必须有这一层，而 accept-12c（真 HTTP）不够：
# 真 HTTP 验的是**接口层**。而用户能亲手复现的形态是**界面**——
# 「我登 chen.jie 看到的是我的会话，换 zhao.min 登进去看到的是他的」。
# 这条链路上还隔着两件事：① Pinia 里的内存数据有没有在登出时清掉
#（**同一浏览器不刷新页面换账号**才验得到；两个 context 等于两个浏览器，验不到任何东西）；
# ② 列表与历史渲染是不是真按后端返回的画（后端隔离了但前端 merge 两个 store，等于没隔离）。
# ⚠️ 它是 .mjs 不是 .py：跑在 node 里，靠 playwright 驱动真 Chromium。
#   改任何东西前先看文件头「唯一的两处桩」—— 只桩掉 ask/stream 的返回体，
#   放行真请求（整个mock 掉的话后端不建会话，就没东西可验了）。
# ⚠️ 它会临时改 chen.jie / zhao.min 的密码（要拿真 token 只能真登录），
#   收尾换成新随机临时密码 + 强制改密。收尾三步各自独立 try，崩在一步不影响后面。
accept-12c-ui:
	@NODE_PATH=$$HOME/.workbuddy/binaries/node/workspace/node_modules \
		node tests/acceptance_p2_12c_ui.mjs

# ---------- 异步解析 Worker（P0-3a）----------
# 池、并发、超时、投递语义**全部在 worker/app.py 里按 settings 配置**，
# 所以这里不传 --concurrency / --pool / --max-tasks-per-child ——
# 同一个参数在两处（.env 与 Makefile）配，就必然有一次只改了一边。
# 唯一留在命令行的是日志级别（它属于「这一次怎么跑」，不是应用配置）。
worker:
	$(VENV)/bin/celery -A worker.app worker --loglevel=info

# ---------- 验收（与 make test 是两件事，别混）----------
# make test 是**回归**：队列 / worker / 向量库都打桩或换临时目录，快、离线可跑、必须永远全绿。
# make accept 是**验收**：一处都不打桩 —— 真 MySQL + 真 Redis db1 + 真 worker + 真向量库，
#                        全部走 HTTP，按计划书的验收标准逐条实测。
# ⚠️ 它自己管 worker 的生命周期（起 → kill → 重启 → 停），
#    所以**要求跑之前没有别的 worker 在跑**，否则会误杀。
# 当前脚本对应 docs/PLAN-v2.0.0.md 的 P0-3a（版本号见文件名）。
accept:
	$(PY) tests/acceptance_p0_3a.py

# ---------- 引用反查 + 知识库重建验收（P0-4a）----------
# 与 make accept 同属「不打桩」的验收，区别在两条前提：
#   · 要求**没有** worker 在跑（重建脚本会拒绝并发执行 —— 并发重灌会让切片翻倍）
#   · 会真跑一次 scripts/reindex.py（subprocess），因此会改动 vector_db/
# 这是 P0-4 的一次性成本：遗留切片会被清掉、upload/ 下无记录的文件会被补登记。
# ⚠️ 前置：make infra。别在正跑着 make worker 的终端里跑这个。
accept-p04a:
	$(PY) tests/acceptance_p0_4a.py

# ---------- 模拟员工种子（P2-11d）----------
# 干跑是默认：写的是「账号 + 密码」，参数敲错不该直接生效（沿用 reindex 的规矩）。
# 干跑只打印计划，一个字都不写；--apply 才落库，且**可反复跑**（重跑只同步资料，
# 不动密码、不动 status —— 管理员改过的密码不该被脚本打回临时密码）。
# 临时密码只显示一次，且脚本走 print 不走 logging，所以不会进 app.log。
seed-users:
	$(PY) scripts/seed_users.py

seed-users-apply:
	$(PY) scripts/seed_users.py --apply

# 手动测试用的固定密码账号（P2-12c）----------
# 为什么要有它：种子脚本给的全是**随机**临时密码（只显示一次），
# 而验收脚本每轮跑完还会把密码换成新的随机值 —— 于是「能不能自己手动测」
# 被凭据挡住了，这不是功能问题。详见 docs/手动验收清单-v2.0.0.md §4.7。
# 产出三个账号（两档role）：
#   chen.jie  / DevTest2026!Aa   role=user  → 只能登主应用 5173
#   zhao.min  / DevTest2026!Bb   role=user  → 只能登主应用 5173
#   wu.jing   / DevAdmin2026!Aa  role=admin → 5173 + 管理端 5174
# ⚠️ **重置密码测完之后要再跑一次 --apply**，否则被重置的那个账号进不去了。
# ⚠️ 本机开发用，别带到生产（生产由管理员在管理端发放，明文只显示一次）。
dev-test-accounts:
	$(PY) scripts/dev_test_accounts.py

dev-test-accounts-apply:
	$(PY) scripts/dev_test_accounts.py --apply

# 还原成种子形态：改回随机临时密码 + 强制改密。
dev-test-accounts-reset:
	$(PY) scripts/dev_test_accounts.py --reset

# 迁移往返验收（P2-11a）----------
# 与上面几个 accept 的区别：它验的是**迁移本身能不能安全来回**，不是业务功能。
# 做法是真的 downgrade 到 0002 再 upgrade 回 head，中间核对
#   · 表增删是否符合预期（department/position 建了又删、is_active 下线又回归）
#   · **非空表**上重新 upgrade 会不会报错（employee_no 的默认值就在这里被验证）
#   · 往返之后 compare_metadata 仍然为 0（结构零漂移的往返版）
#   · 存量业务数据一行不少（35 文档 / 90 切片 / 会话 / 消息）
# ⚠️ 它会改**数据库结构**（虽然最终回到 head）。跑之前不要有别的进程在改库。
accept-p211a:
	$(PY) tests/acceptance_p2_11a.py

# ---------- 前端验收（P0-3b）----------
# 与 make accept 一样是「不打桩」的验收，区别在**它驱动真浏览器**：
# 真 NestJS 网关登录（也就真鉴权）、真上传、真 Celery Worker 解析、在真 Chromium 里读 DOM。
# 之所以必须用浏览器：本次改造的验收对象（状态列真的在轮询、切走页面后提示还在、
# 按钮按状态置灰、失败原因可读）全是 DOM 行为，HTTP 断言里看不见。
# 只有两处桩，且都是**前端渲染分支**（脚本头注释写明了是哪两处、为什么）：
# /api/v1/system/queue 的 worker 存活、文档列表里注入一条 pending 记录。
# ⚠️ 前置：make infra + 四端全在（make api / gateway / frontend / worker）。
# playwright 装在全球 node_modules 下，而 ESM 的 import 不认 NODE_PATH
# （脚本内部用 createRequire 借道 CJS 才拿得到），所以这里显式把路径传进去。
accept-ui:
	NODE_PATH="$$(npm root -g)" $(NODE) tests/acceptance_p0_3b_ui.mjs

# ---------- 前端验收（P0-4b 引用可点击）----------
# 与 accept-ui 同一套打法（真浏览器读 DOM），但不需要 worker：
# 它问一个真问题，然后验「点引用 → 展开切片全文」这条交互链。
# 只有一处桩：把反查请求改成 404，验「后端说查不到时前端展示后端那句人话」。
# 为什么必须用桩：文档真的删掉之后这条引用就检索不到了，场景无法用真链路复现。
# ⚠️ 前置：make infra + 三端在跑（make api / gateway / frontend），
#    且知识库里至少有一份已解析成功的文档（否则问不出引用）。
accept-ui-p04b:
	NODE_PATH="$$(npm root -g)" $(NODE) tests/acceptance_p0_4b_ui.mjs

# ---------- 知识库重建（P0-4a）----------
# 干跑是**默认**：这个脚本会重灌整库并删除遗留切片，不该在敲错命令时就直接动数据。
# 所以拆成两个目标，reindex 永远安全，reindex-apply 才是要动手的那个。
# ⚠️ 执行前请先停掉 make worker —— 见 scripts/reindex.py 文件头「为什么拒绝并发执行」。
reindex:
	$(PY) scripts/reindex.py

reindex-apply:
	$(PY) scripts/reindex.py --apply

# ---------- 会话冒烟（真链路，P0-4a 之后）----------
# 与上面两个「重灌知识库」不同，这里不碰知识库：它**用**知识库跑一轮完整的三段会话，
# 验四件事 —— 多轮上下文真的带进去了 / 每条引用都能反查到原文 /
# session 与 chat_message 落库条数对得上 / 没有孤儿切片。
# 不打桩：真后端（直连 8000，不经网关）+ 真 Chroma + 真 MySQL + 真模型。
# 问的三个问题都能在 docs/guoquan-kb/ 里查到答案 —— 问不到是知识库的锅，
# 脚本会变成「假的通过」，所以别随手改问题。
# ⚠️ 前置：make infra + make api。
# 复核已有会话（不新增提问）：make smoke-session SESSION_ID=<id>
smoke-session:
	$(PY) scripts/smoke_session.py $(if $(SESSION_ID),--session-id $(SESSION_ID),)

ollama:
	@curl -s http://localhost:11434/api/tags | head -c 200; echo

# ---------- 本地中间件（MySQL + Redis + Chroma，P1-5a / p1.5c）----------
# 决策 D1：中间件容器化、应用裸跑。应用通过 127.0.0.1 连这些端口，
# 因此容器端口只绑回环地址（见 docker-compose.yml 的注释）。
# p1.5c 起 chroma 进默认 profile：backend / worker 经 HttpClient 共享服务端索引。
infra:
	$(DOCKER) compose up -d mysql redis chroma
	@echo ""
	@echo "中间件已启动（mysql + redis + chroma）。自检：make infra-check"

infra-check:
	@bash scripts/infra-check.sh "$(DOCKER)"

infra-logs:
	$(DOCKER) compose logs -f --tail=50

# 停容器，保留容器与数据（再 start 即可恢复）
infra-stop:
	$(DOCKER) compose stop

# 移除容器与网络；volume 保留，数据不丢
infra-down:
	$(DOCKER) compose down
	@echo ""
	@echo "容器已移除，volume（mysql_data / redis_data）与 bind mount（vector_db）保留，业务数据未丢。"
	@echo "如需彻底清空：$(DOCKER) compose down -v   ⚠️ 会删除全部业务数据"

# ---------- 全栈容器（P1-5b）----------
# 应用服务挂在 `full` profile 下（原因见 docker-compose.yml 头部注释）：
# 不加 --profile 的命令看到的只有中间件，与 P1-5a 时期行为一致。
#
# ⚠️ 起全栈前先停掉宿主机上裸跑的 backend(8000) / gateway(3000) / frontend(5173)，
# 否则端口冲突会让容器反复重启（frontend 用的是 8080，不冲突，但 gateway 的 3000 会）。
stack-up:
	$(DOCKER) compose --profile full up -d --build
	@echo ""
	@echo "全栈已启动。前端入口：http://127.0.0.1:$(FRONTEND_PORT)  网关：http://127.0.0.1:$(GATEWAY_PORT)"
	@echo "看状态：make stack-ps      看日志：make stack-logs"

stack-ps:
	$(DOCKER) compose --profile full ps

stack-logs:
	$(DOCKER) compose --profile full logs -f --tail=80

# 只停应用服务，中间件继续跑（日常开发还要用）
stack-down:
	$(DOCKER) compose --profile full stop backend worker gateway frontend
	@echo ""
	@echo "应用容器已停，中间件仍在跑（要一起停：make infra-stop）。"

# 重建某个服务的镜像（改了 Dockerfile 或依赖之后）
# 例：make stack-rebuild s=backend
stack-rebuild:
	@test -n "$(s)" || (echo "用法：make stack-rebuild s=backend|worker|gateway|frontend" && exit 1)
	$(DOCKER) compose --profile full up -d --build $(s)

# ---------- 数据库迁移（Alembic，P0-1）----------
# 连接串不在这里传 —— alembic/env.py 从 config/settings.py（即 .env）读取，
# 避免密码在 alembic.ini 里出现第二份。
ALEMBIC := $(VENV)/bin/alembic

db-upgrade:
	$(ALEMBIC) upgrade head

db-current:
	@$(ALEMBIC) current 2>&1 | grep -v "^INFO" | tail -3

db-downgrade:
	$(ALEMBIC) downgrade -1

# 用法：make db-revision M="add xxx column"
db-revision:
	@if [ -z "$(M)" ]; then echo "❌ 必须传说明：make db-revision M=\"add xxx\""; exit 1; fi
	$(ALEMBIC) revision -m "$(M)"

# 离线模式：只把 DDL 打到 stdout，不连库。生产库账号通常没有 DDL 权限，
# 走这条路可以把变更交给 DBA 审。
db-sql:
	$(ALEMBIC) upgrade head --sql

clean:
	rm -rf $(VENV) __pycache__ */__pycache__
