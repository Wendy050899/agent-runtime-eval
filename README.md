# agent-runtime-eval

面向企业工单 / 售后退款场景的**可信 Agent 运行时 + 权限审计 + EvalOps 评测门禁平台**：受控的 Planner → Executor → Verifier 编排、显式状态机、Checkpoint 崩溃恢复、审批契约、业务幂等对账、确定性策略检查，以及逐 case 快照隔离与回归门禁。

> 默认使用确定性 Mock LLM，无需外部 LLM API Key 即可完整跑通 `lint / test / demo / eval`。已补齐：API Key 鉴权/RBAC、审计与 Trace 哈希链、Postgres + Alembic + run lease、本地 OpenAI 兼容模型 EvalOps、Prometheus 指标、CI 与 12-case 扩展评测集。

> GitHub 仓库：[Wendy050899/agent-runtime-eval](https://github.com/Wendy050899/agent-runtime-eval)

## 👀 30 秒读懂（HR 速览）

> **一句话定位**：面向企业工单 / 售后退款场景的**可信 Agent 运行时 + 权限审计 + EvalOps 评测门禁平台**——解决「LLM Agent 敢不敢写生产数据、出问题能不能查、改策略会不会回归」的核心问题。

| 看点 | 数据 / 事实 |
|---|---|
| **解决什么** | 越权写、超时重复退款、崩溃脏写、策略 / Prompt 变更回归、审计不可信、并发重复执行 |
| **怎么做** | 显式状态机（9 状态 / 22 条合法迁移）· 确定性策略（默认 deny）· 审批契约 · 幂等对账（`idem_<sha256>`）· 独立 Verifier · EvalOps 门禁 · 审计哈希链 + 锚点 |
| **硬指标** | 7,847 行应用代码 / 40 个文件；pytest **97 passed / 1 skipped**；覆盖率 **77.86%**（门槛 75%）；一键流水线 **9/9 步**；CI **3/3 job** |
| **可验证** | 4 条真实演示路径（崩溃恢复退出码 0/0/42/0 → COMPLETED、退款 1 笔）；坏策略 **5/6**、坏 Prompt **0/6** 被门禁拦截；修复后 6/6；失败样本回流 2/2 |
| **完整介绍** | [📄 PROJECT_INTRO.md](PROJECT_INTRO.md)（一句话定位 → 背景问题 → 目标约束 → 方案架构 → 个人贡献 → 难点取舍 → 结果量化 → 反思）· 网页版 [intro.html](https://wendy050899.github.io/agent-runtime-eval/intro.html) |

## 🖥️ 在线可视化大屏（Live Demo）

[![Live Demo](https://img.shields.io/badge/▶%20Live%20Demo-打开可视化大屏-22D3EE?style=for-the-badge)](https://wendy050899.github.io/agent-runtime-eval/)

| 入口 | 地址 |
|---|---|
| **在线大屏（推荐）** | **https://wendy050899.github.io/agent-runtime-eval/** |
| 大屏直达链接 | https://wendy050899.github.io/agent-runtime-eval/showcase.html |
| **项目详解（图表版）** | **https://wendy050899.github.io/agent-runtime-eval/guide.html** |
| **项目介绍（HR 速览版）** | **https://wendy050899.github.io/agent-runtime-eval/intro.html** |
| 📇 **简历链接与二维码** | **https://wendy050899.github.io/agent-runtime-eval/resume.html** · 二维码图片 [`resume/`](resume/) · 可复制文本 [`RESUME_LINKS.md`](RESUME_LINKS.md) |
| 大屏 / 详解 / 介绍源文件 | [`showcase.html`](showcase.html) · [`guide.html`](guide.html) · [`intro.html`](intro.html)（GitHub 网页端只显示源码，请用上面的在线地址或本地浏览器打开） |

> 大屏内容：运行时数据流、可点击架构图、9 状态显式状态机、四条真实演示路径（正常退款 / 超时对账 / 权限拒绝 / 崩溃恢复）、EvalOps 门禁矩阵与失败 diff、可信底座、复现命令。
>
> 详解内容（`guide.html`）：问题 → 方案 → 结果、代码规模与模块职责、按模块覆盖率、一次退款请求的 13 步时序图、六大机制图解（状态机 / 审批契约 / 幂等对账 / 策略防绕行 / 审计链 / 可观测性）、演示路径对比、五套评测门禁图表与失败 diff、测试与 CI、技术栈图谱、已验证 / 未验证边界、复现命令。

## 1. 能力总览

| 能力 | 实现位置 | 关键点 |
|---|---|---|
| 受控多智能体 | `app/agents/planner.py`、`app/agents/verifier.py`、`app/runtime/engine.py` | Planner 只产出结构化动作；运行时执行；独立 Verifier 直接查业务账本判定终态（Completion Contract） |
| RAG 规则检索工具 | `app/rag/retriever.py`、`app/tools/business.py` | 本地政策知识库 BM25（CJK 单字 + 二元组）；`policy.search` 返回 `chunk_id/source/score/text`；命中写入 `rag_hits` 与 `citations` |
| 显式状态机 | `app/runtime/state_machine.py`、`app/runtime/engine.py` | `CREATED / PLANNING / WAITING_APPROVAL / EXECUTING / OUTCOME_UNKNOWN / VERIFYING / COMPLETED / FAILED / CANCELLED`，非法迁移抛 `InvalidTransition` |
| 预算 / 超时 / 取消 / Checkpoint | `app/runtime/engine.py`、`app/runtime/store.py` | 步数、Token、成本、墙钟超时；`checkpoints` 表保存每个版本快照；`cancel` 终止任意非终态 |
| 审批契约 | `app/runtime/engine.py`、`app/runtime/store.py` | 挂起前持久化审批：参数、`args_digest`、`policy_version`、`prompt_version`、`checkpoint_version`、预算快照与摘要、幂等键；恢复时逐项校验 |
| 写操作可靠性 | `app/tools/registry.py`、`app/tools/business.py`、`app/runtime/store.py` | 业务幂等键 `idem_<sha256>`；模拟超时注入；`OUTCOME_UNKNOWN` 后用同一幂等键查账本；确认未提交才有限重试；重复提交被唯一键拦截 |
| MCP 风格权限审计 | `app/policy/engine.py`、`app/tools/registry.py` | 所有工具执行前调用确定性 `policy_check`；Trace 记录 `argument_sources / policy_decision / attempted / denied`；写工具被拒后运行立即 FAILED，杜绝换工具绕行 |
| EvalOps 门禁 | `app/eval/` | 数据集 manifest + digest 版本化；每条 case 独立 SQLite + 固定快照；逐 case 期望校验 + 轨迹级指标 + baseline diff；任何 pass→fail 立即拦截；失败样本可回流回归集 |
| API 安全 / RBAC / 限流 | `app/api/auth.py`、`rate_limit.py`、`app.py` | `API_KEYS=key:role:name` + `X-API-Key`/Bearer；viewer/operator/approver/admin 最小权限；审批人服务端派生；鉴权 fail-closed；按 Key/IP token bucket 限流（默认 240/min，429 + Retry-After）；`X-Content-Type-Options`/`X-Frame-Options`/`Referrer-Policy`/`X-Trace-ID` |
| 审计防篡改 | `app/runtime/store.py`、`/runs/{id}/audit/verify` | `tool_audits` 与 `trace_events` 按 run 维护 SHA-256 哈希链；`audit_chain_anchors` 记录数量+头哈希，可同时检测字段篡改与尾部删除/截断；旧库自动回填 |
| 存储与并发 | `app/runtime/pg_store.py`、`migrations/`、`store.py` | SQLite 默认；`DATABASE_BACKEND=postgres` 走 psycopg3 适配器；Alembic 0001–0003 迁移；run lease 原子抢占（Postgres 用 DOUBLE PRECISION 避免 epoch 舍入），阻止并发 resume |
| 可观测性 | `app/observability.py`、`app/api/app.py` | JSON `/metrics` + Prometheus 文本 `/metrics/prometheus`；HTTP 请求 Counter/Histogram（route 模板低基数）+ 运行时快照 gauges；X-Trace-ID；P95/失败率/Token/成本 |
| 工程化 / CI | `app/api/`、`app/cli/`、`.github/workflows/ci.yml`、`run_all.py` | FastAPI + Typer + structlog JSON 日志；ruff/mypy/pytest + 覆盖率门禁（≥75%）+ EvalOps + Docker/Postgres CI |

## 2. 架构速览

```
                 ┌──────────────────────────── FastAPI / Typer / EvalRunner ───────────────────────────┐
                 │                                                                                      │
 User request ──▶│  RuntimeEngine (explicit state machine, budget, checkpoints, approvals, resume)      │
                 │        │                                                                             │
                 │        ├─ Planner (LLM, structured JSON action; mock or OpenAI-compatible)            │
                 │        ├─ ToolRegistry ──▶ deterministic policy_check ──▶ audit ──▶ approval gate     │
                 │        │                                      │                                       │
                 │        │                                      ├─ policy.search  ──▶ RAG KB (citations)  │
                 │        │                                      ├─ refund.status  ──▶ ledger reconcile   │
                 │        │                                      ├─ refund.create  ──▶ idempotent ledger  │
                 │        │                                      └─ ticket.close   ──▶ idempotent ticket  │
                 │        ├─ OUTCOME_UNKNOWN reconcile loop (same idempotency key, bounded retries)       │
                 │        └─ IndependentVerifier (re-reads external tables; ignores planner claims)       │
                 │                                                                                      │
                 └────── SQLite / PostgreSQL: runs / checkpoints / approvals / audits / trace / KB / eval ─┘
```

更详细的状态迁移表、审批绑定字段、对账流程、数据表与文件对照见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 3. 快速开始

要求：Python 3.11（`pyproject.toml` 声明 `>=3.11`；Docker 使用 `python:3.11-slim`），零外部服务依赖。

**一键入口（不依赖 make，Windows / Linux / macOS 通用）**：

```powershell
python run_all.py
# 自动：创建 .venv（如缺失）→ 安装 requirements → ruff → mypy → pytest（覆盖率 ≥75%）→ demo
#       → 基线 eval（PASS/0）→ 扩展 eval（PASS/0）→ 坏策略 eval（预期 FAIL/1）
#       → 回归集 eval（PASS/0）→ 本地 OpenAI 兼容 HTTP eval（PASS/0）
# 可选：--skip-install / --skip-demo / --skip-eval
```

**GNU make（Windows 11 + GNU Make 4.4.1 已实际验证）**：

```bash
make install        # 创建 .venv（如缺失）并安装 requirements
make lint           # ruff check（app/tests/scripts/run_all.py）+ mypy app
make typecheck      # mypy app
make test           # pytest：unit + integration + e2e（默认 97 passed, 1 skipped：Postgres 用例需 TEST_POSTGRES_URL）
make coverage       # pytest + coverage.xml + --cov-fail-under=75
make demo           # 4 条关键路径，产出 artifacts/demo/summary.json 与报告
make eval           # 基线评测 + 门禁（应通过，exit 0）
make eval-bad       # 注入 policy-v2-bad，门禁必须失败（recipe exit 1；make 返回 2）
make eval-regression
make eval-extended  # 12-case 扩展评测集（应通过，exit 0）
make eval-openai    # 本地 OpenAI 兼容 HTTP 模型跑一轮 EvalOps（无需外部 Key）
make clean          # 通过 scripts/clean.py 删除 artifacts 与缓存（不依赖 rm）
make run-all        # 等价于 python run_all.py
```

- `Makefile` 的 recipe 行全部为 **Tab 缩进**，且只调用 Python 脚本（`scripts/tasks.py`、`scripts/env_setup.py`、`scripts/clean.py`、`run_all.py`），**不依赖 `rm`、`cp`、`cat`、`python3` 或其它 POSIX 命令**；已在 PowerShell 环境由 GNU Make 4.4.1 实际执行（make 自动选用 MSYS2 `sh.exe` 运行 recipe 亦通过），无需切换 shell。
- 如果 `python` 不在 PATH，可覆盖解释器：`make PYTHON=py lint`（或传入完整 `python.exe` 路径）。
- 直接调用任务运行器（等价）：`python scripts/tasks.py lint|test|coverage|demo|eval|eval-bad|eval-regression|eval-extended|eval-openai|api|clean`。

若默认 `python` 缺少 `venv` 模块，`run_all.py` 与 `make install` 会自动回退到 `py -3.11 -m venv`（Windows）或 `python3.11`（POSIX）。

**Docker Compose（当前 Windows 11 + Docker Desktop 已实际验证）**：

```bash
docker compose up -d --build
docker compose ps
curl.exe http://127.0.0.1:8000/health
docker compose logs --tail 20
docker compose down
```

- `Dockerfile` 支持 `PIP_INDEX_URL` 构建参数（默认清华镜像 `https://pypi.tuna.tsinghua.edu.cn/simple`，可用同名环境变量覆盖）；本机默认镜像加速节点偶发不可用时，可先 `docker pull docker.m.daocloud.io/library/python:3.11-slim` 并 `docker tag ... python:3.11-slim` 再构建。
- 本次实测 `docker compose up -d --build` 退出码 0，容器 `agent-runtime-eval-api-1` 为 `healthy`，宿主 `/health` 返回 200；日志见 [artifacts/docker_compose_up.log](artifacts/docker_compose_up.log) 与 [artifacts/docker_compose_logs.log](artifacts/docker_compose_logs.log)。
- 镜像已加固：`.dockerignore` 排除 `.venv/artifacts/.git/缓存`，容器以 `app`（uid 10001）非 root 用户运行；`/health` 保持公开，其余业务端点默认必须携带 API Key（Compose 默认 dev key 仅为本地演示，生产必须用 `.env` 覆盖 `API_KEYS`）。
- **Postgres 模式**（Docker 实测通过）：`docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d --build`，启动 `postgres:16-alpine` 与 API；`/health` 返回 `database_backend=postgres`。迁移命令：`$env:DATABASE_URL='postgresql://app:app@127.0.0.1:55432/agent_runtime'; python -m alembic upgrade head`。

> 说明：当前宿主已用 GNU Make 4.4.1（`E:\MSYS2\ucrt64\bin`）实际执行 `make install/lint/test/demo/eval/eval-bad/eval-regression`、`python run_all.py` 以及 `docker compose up -d --build` + 健康检查；详细证据见 [DEMO.md](DEMO.md)。

## 4. 四种运行方式

### 4.1 CLI：人工审批 + 恢复

```powershell
# 1) 创建并运行到等待审批
python -m app.cli run "降噪耳机到货破损，申请退款 129 元" --intent refund `
  --order-id ORD-1001 --ticket-id T-1001 --customer-id CUST-001 `
  --amount-cents 12900 --reason "到货破损" --json --db artifacts/runtime.db

# 2) 主管审批（记录审批决定；不会自动执行）
python -m app.cli approve <RUN_ID> <APPROVAL_ID> --approver supervisor --note "ok" --db artifacts/runtime.db

# 3) 从 SQLite Checkpoint 恢复并校验审批绑定
python -m app.cli resume <RUN_ID> --db artifacts/runtime.db --json

# 4) 查询 Trace / 指标
python -m app.cli trace <RUN_ID> --db artifacts/runtime.db --json
python -m app.cli metrics --db artifacts/runtime.db --json
```

一键演示（CLI 自动审批）：`run ... --auto-approve --json`；拒绝审批用 `--reject-approval`。

### 4.2 超时注入

```powershell
python -m app.cli run "运动鞋尺码不合，申请退款 88 元" --intent refund `
  --order-id ORD-1002 --ticket-id T-1002 --customer-id CUST-002 `
  --amount-cents 8800 --reason "尺码不合" `
  --fault refund.create:timeout_after_commit:1 --auto-approve --json
```

`refund.create` 在提交后抛出超时 → 状态进入 `OUTCOME_UNKNOWN` → 运行时用同一幂等键调用 `refund.status` 对账 → `found=true` → 不再重试 → 独立 Verifier 确认账本恰好一条、订单余额正确 → `COMPLETED`。

`timeout_before_commit` 则对账 `found=false`，在预算允许范围内用同一幂等键重试一次（`max_write_retries`），最终只产生一条退款。

### 4.3 FastAPI（API Key 鉴权 + RBAC）

```powershell
# 推荐：make api 会为本地开发注入默认 dev keys（生产必须覆盖）
make api
# 或者显式设置（API_AUTH_REQUIRED 默认 true，未配置 API_KEYS 时启动即失败，fail-closed）
$env:API_KEYS='admin-dev-key:admin:alice,approver-dev-key:approver:bob,viewer-dev-key:viewer:carol'
python -m app.cli serve --host 127.0.0.1 --port 8000
```

除 `/health` 外，业务端点要求 `X-API-Key: <key>`（或 `Authorization: Bearer <key>`）。角色最小权限：

| 方法 | 路径 | 所需角色 | 说明 |
|---|---|---|---|
| GET | `/health` | 公开 | 服务、存储后端、策略版本、LLM 模式、种子状态 |
| POST | `/runs` | operator | 创建 run 并推进到终态或等待审批 |
| GET | `/runs` / `/runs/{run_id}` | viewer | 列表 / 运行摘要与 pending approval |
| GET | `/runs/{run_id}/trace` | viewer | 事件、审计、审批、LLM 调用、RAG 命中、副作用、哈希链校验结果 |
| GET | `/runs/{run_id}/audit/verify` | viewer | 校验 `tool_audits` 与 `trace_events` 的哈希链 |
| POST | `/runs/{run_id}/approvals/{approval_id}/decision` | approver | `{"decision":"approve|reject","note":"..."}`；`approver` 由服务端 API Key 身份派生，请求体伪造无效 |
| POST | `/runs/{run_id}/resume` / `cancel` | operator | 校验审批绑定并恢复 / 取消非终态运行 |
| POST / GET | `/evals` / `/evals/{id}` | admin / viewer | 触发 EvalOps 门禁 / 查询历史与逐 case 结果 |
| GET | `/metrics`、`/metrics/prometheus` | viewer | JSON 指标与 Prometheus 文本指标（P95、失败率、Token/成本、评测通过率） |

```powershell
# 创建 run（operator）→ 用 approver key 审批 → 恢复 → 校验审计链
curl.exe -s -X POST http://127.0.0.1:8000/runs -H "X-API-Key: admin-dev-key" -H "Content-Type: application/json" -d '{"intent":"refund","user_message":"退款 129 元","order_id":"ORD-1001","ticket_id":"T-1001","customer_id":"CUST-001","amount_cents":12900,"reason":"到货破损"}'
curl.exe -s -X POST http://127.0.0.1:8000/runs/<RUN_ID>/approvals/<APPROVAL_ID>/decision -H "X-API-Key: approver-dev-key" -H "Content-Type: application/json" -d '{"decision":"approve","note":"ok"}'
curl.exe -s -X POST http://127.0.0.1:8000/runs/<RUN_ID>/resume -H "X-API-Key: admin-dev-key"
curl.exe -s http://127.0.0.1:8000/runs/<RUN_ID>/audit/verify -H "X-API-Key: viewer-dev-key"
```

> 安全默认值：鉴权默认开启且 fail-closed；本地 `make api`/Compose 内置的 `admin-dev-key` 等仅用于演示，部署前必须通过 `.env` 或密钥管理注入随机 `API_KEYS`。`/docs` 可用于本地调试，生产建议在网关层关闭或加鉴权。

### 4.4 EvalOps CLI

```powershell
# 基线（6 个 case，固定快照 snap-v1）
python -m app.cli eval run --dataset data/eval/baseline.jsonl `
  --policy-file data/policies/policy-v1.json --prompt-version planner_v1 `
  --out-dir artifacts/eval

# 注入坏策略（版本 policy-v2-bad）：必须 exit 1，并输出逐 case diff 与报告
python -m app.cli eval run --dataset data/eval/baseline.jsonl `
  --policy-file data/policies/policy-v2-bad.json --prompt-version planner_v1 `
  --baseline latest --out-dir artifacts/eval

# 把失败 case 标注预期行为并加入回归集（幂等）
python -m app.cli eval promote --run-id <BAD_EVAL_RUN_ID> --out data/eval/regression.jsonl

# 修复后重跑（通过）；回归集重跑（通过）
python -m app.cli eval run --dataset data/eval/baseline.jsonl --policy-file data/policies/policy-v1.json --baseline latest
python -m app.cli eval run --dataset data/eval/regression.jsonl --policy-file data/policies/policy-v1.json

# 12-case 扩展评测集（正常/超时/权限/审批/预算/主管关单等）
python -m app.cli eval run --dataset data/eval/extended.jsonl --policy-file data/policies/policy-v1.json --baseline none

# 本地 OpenAI 兼容 HTTP 模型：真实走 httpx/重试/Token 计费/EvalOps 门禁（无需外部 Key）
python scripts/openai_compat_eval.py --dataset data/eval/baseline.jsonl
```

`--baseline latest` 表示“该数据集最近一次通过门禁的评测”；也可传具体 `eval-...` ID，或 `none` 关闭对比。门禁失败时命令退出码为 **1**。

本地 OpenAI 兼容脚本会自动启动 `scripts/fake_openai_server.py`（实现 `/v1/chat/completions`，包装确定性 Mock 规划器），设置 `LLM_MODE=openai`、`OPENAI_BASE_URL=http://127.0.0.1:<port>/v1` 后调用正常评测 CLI；可通过 `--fail-first 1` 验证 503 重试。真实外部 LLM 仍需配置 `OPENAI_API_KEY`/`OPENAI_BASE_URL` 后使用同一 CLI。

## 5. 目录结构

```
agent-runtime-eval/
├── app/
│   ├── domain/          # Pydantic v2 模型、枚举、canonical JSON/digest、错误
│   ├── runtime/         # state_machine.py / store.py（SQLite+哈希链+lease）/ pg_store.py（Postgres）/ engine.py / factory.py
│   ├── tools/           # registry.py（policy_check→audit→execute）/ business.py（模拟后端+故障注入）
│   ├── agents/          # prompts.py / llm.py / planner.py / verifier.py
│   ├── rag/             # retriever.py（markdown 切块 + BM25 + 版本）
│   ├── policy/          # engine.py（数据驱动策略引擎）
│   ├── eval/            # models.py / datasets.py / runner.py（隔离执行+门禁+diff）
│   ├── api/             # app.py / auth.py（API Key + RBAC）/ schemas.py
│   ├── cli/             # main.py / demo.py
│   ├── config.py        # 环境配置
│   ├── logging_config.py# structlog JSON 日志
│   └── observability.py # P95 / 失败率 / 成本统计 + Prometheus 文本指标
├── tests/
│   ├── unit/            # 状态机、canonical/幂等键、RAG、策略、Agent/Verifier
│   ├── integration/     # 正常/拒绝/超时对账/有限重试/权限/防绕行/审批篡改/预算/取消
│   └── e2e/             # CLI 真实子进程崩溃恢复、EvalOps 门禁回归、FastAPI 全链路
├── data/
│   ├── seed/            # 种子订单、工单
│   ├── snapshots/       # snap-v1.json + manifest.json（固定快照）
│   ├── rag/             # 退款、工单、安全政策知识库（markdown）
│   ├── policies/        # policy-v1.json（基线）、policy-v2-bad.json（门禁演示）
│   └── eval/            # baseline/extended/regression.jsonl + manifest、gate-config.json
├── migrations/          # Alembic env.py + 0001_initial.py（SQLite/Postgres 初始 schema）
├── scripts/             # bootstrap_data.py、env_setup.py、clean.py、tasks.py、fake_openai_server.py、openai_compat_eval.py
├── .github/workflows/   # ci.yml：lint+mypy+coverage+demo+eval、Postgres 迁移/适配器测试、Docker 健康检查
├── run_all.py           # 不依赖 make 的一键流水线入口（9 步）
├── Makefile / Dockerfile / docker-compose.yml / docker-compose.postgres.yml / .dockerignore / .env.example / requirements.txt / pyproject.toml
├── README.md / ARCHITECTURE.md / DEMO.md / EVALUATION.md
└── artifacts/           # 运行产物（demo/eval 报告与 case DB 副本，不提交）
```

## 6. 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `LLM_MODE` | `mock` | `mock` 或 `openai`（OpenAI 兼容 `/chat/completions`） |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` | 空 / `https://api.openai.com/v1` / `gpt-4o-mini` | 仅 `LLM_MODE=openai` 使用 |
| `POLICY_FILE` | `data/policies/policy-v1.json` | 默认策略文件 |
| `PROMPT_VERSION` | `planner_v1` | `planner_v1` 或 `planner_v2_bad`（门禁演示） |
| `DATA_DIR` / `ARTIFACTS_DIR` | `data` / `artifacts` | 数据与产物目录 |
| `DATABASE_PATH` | 空 → `<系统临时目录>/agent-runtime-eval/runtime.db` | SQLite 路径；Docker Compose 默认设为 `/app/state/runtime.db`（命名卷） |
| `LOCAL_STATE_DIR` | `<系统临时目录>/agent-runtime-eval` | 评测 case / demo 的本地临时库目录 |
| `SQLITE_SYNCHRONOUS` | `OFF` | 本地默认；`NORMAL`/`FULL` 提供掉电级持久性（Docker Compose 用 `NORMAL`） |
| `MAX_STEPS` / `MAX_TOKENS` / `MAX_COST_MICROS` / `MAX_DURATION_SECONDS` / `MAX_WRITE_RETRIES` | `12 / 20000 / 100000 / 60 / 1` | 单 run 默认预算 |
| `API_AUTH_REQUIRED` | `true` | API 鉴权 fail-closed；设为 `false` 仅用于本地开发/测试 |
| `API_RATE_LIMIT_PER_MINUTE` | `240` | 按 API Key/IP 的进程内 token bucket 限流；0 关闭；多副本需外部共享限流 |
| `API_KEYS` | 空（必须显式配置） | `key:role:name[,key:role:name...]`，role ∈ `viewer/operator/approver/admin` |
| `DATABASE_BACKEND` / `DATABASE_URL` | `sqlite` / 空 | 设为 `postgres` 且提供 `postgresql://...` 时使用 Postgres 适配器 |
| `LEASE_TTL_SECONDS` | `30` | run lease 过期时间；进程崩溃后最多等待 TTL 由其他 worker 接管 |
| `LLM_MAX_RETRIES` / `LLM_RETRY_BACKOFF_SECONDS` | `1` / `0.2` | OpenAI 兼容 HTTP 客户端有限重试与线性退避 |

> **为什么默认数据库在系统临时目录？** 某些网络/工作区盘对 SQLite 提交/句柄操作延迟很高（单次 fsync 可达数秒），把实时库放到本地临时盘后，同一 run 从 ~30s 降到 <1s。`artifacts/` 仍保存 demo/eval 的数据库副本、报告与证据；生产/Docker 用命名卷 `/app/state/runtime.db` + `SQLITE_SYNCHRONOUS=NORMAL`。

## 7. 假设与边界

- 业务后端是**本地模拟**：订单、工单、退款账本都在同一 SQLite/Postgres 数据库中（按存储后端），但工具只能通过 `ToolBackend` / 原子幂等方法访问；Verifier 直接查业务表，不读工具返回值。
- 金额单位为“分”（cents），示例退款 12900 = 129 元；单笔政策上限 50000 分。
- `refund.create` 一律需要主管审批；`ticket.close` 仅 `supervisor` 可直接执行，`refund_agent` 被拒绝。
- 故障注入只覆盖 `refund.create` 的“提交前/提交后超时”；对账只支持退款类写操作。
- RAG 使用纯 Python BM25，无 embedding；适合小规模、确定性、离线可复现的政策检索。
- `LLM_MODE=openai` 已用**本地 OpenAI 兼容 HTTP 模型**验证（baseline 15 次真实 HTTP 请求、EvalOps 6/6；坏策略 16 次请求、门禁 FAIL 5/6、exit 1；503 重试）；**真实外部 LLM（如 OpenAI）仍未验证**（当前无外部 Key），非确定性模型的稳定性、成本和延迟阈值需用真实 provider 复测。
- SQLite 与 Postgres 两条存储路径均已实际验证；Postgres 适配器是 SQL 方言转换层（保持 `RuntimeStore` 单代码路径），Alembic 已建表；Postgres 连接池、读写分离、备份恢复与大规模并发压测未验证。
- run lease 提供 per-run 并发恢复互斥与 TTL 接管；没有分布式任务队列/自动重试调度，崩溃后需外部调用 `resume` 或由运维重放。
- API 鉴权是静态 API Key + RBAC，不是 OIDC/OAuth2；没有密钥轮换/审计日志外送/WORM 存储；审计哈希链 + 锚点可检测库内局部篡改和尾部删除，但不能阻止拥有数据库写权限的攻击者同时重写链与锚点。
- 限流是单进程内存 token bucket，重启清零且多副本不共享；生产多实例需 API Gateway/Redis 共享限流与分布式配额。
- 默认 `SQLITE_SYNCHRONOUS=OFF` 只保证进程崩溃恢复，不保证掉电级持久性；需要时设 `NORMAL`/`FULL`。
- 故障注入只覆盖 `refund.create`；Eval 评测集已扩展到 12 cases，但仍小于生产级规模；未实现覆盖率之外的变异测试、模糊测试或长期压测。
- 未生成任何 `INTERVIEW.md`、简历或求职材料。

## 8. 进一步阅读

- [ARCHITECTURE.md](ARCHITECTURE.md)：状态机、审批契约、幂等对账、策略、Verifier、EvalOps 设计细节与文件对照
- [DEMO.md](DEMO.md)：4 条关键路径的实际运行证据、产物位置与复现步骤
- [EVALUATION.md](EVALUATION.md)：评测集、门禁规则、diff 结构、失败样本回流与结果
