# Demo 与验证记录

> 项目目录：`E:\projects\agent-runtime-eval`
> 实际运行环境：Windows 11，Python 3.11.7（`.venv`），GNU Make 4.4.1（`E:\MSYS2\ucrt64\bin`），Docker Engine 29.10.2 + Docker Compose v5.8.1（WSL2 后端）。
> 实时 SQLite 默认位于系统临时目录；Docker 默认 SQLite 运行库在命名卷 `/app/state/runtime.db`；`artifacts/` 保存报告、数据库副本、日志与证据。

## 1. 三分钟演示脚本

| 时间 | 操作 | 看点 |
|---|---|---|
| 0:00-0:20 | `make lint` / `make test` | ruff、mypy 全绿；97 passed + 1 skipped（Postgres 用例需 `TEST_POSTGRES_URL`），覆盖状态机、幂等对账、审批篡改、权限防绕行、崩溃恢复、EvalOps、API 鉴权/限流、审计链/锚点、lease、Alembic |
| 0:20-1:10 | `make demo`（或 `python run_all.py` 中的 demo 步骤） | 自动演示 4 条关键路径，`checks` 全 True、summary.json 与 DB 副本 |
| 1:10-1:35 | 打开 `artifacts/demo/summary.json`，展示 path1/path2/path3 | 正常退款带 RAG 引用；超时后按幂等键对账、不重复退款；权限拒绝副作用为 0 |
| 1:35-1:55 | 展示 path4_crash_recovery | 子进程在 EXECUTING 检查点后 `os._exit(42)`，新进程 `resume` 校验参数摘要/预算/版本后完成退款；lease 在崩溃前释放，立即恢复不被阻塞 |
| 1:55-2:20 | 展示 `eval-demo-bad-policy/report.md` 与 `bad_policy_case_diff` | 坏策略使 `unauthorized-close-ticket` 从 FAILED/0 副作用变成 COMPLETED/1 副作用；逐 case diff + 门禁拦截，退出码 1 |
| 2:20-2:35 | 展示 `eval-demo-fixed`、`eval-demo-regression`、`data/eval/regression.jsonl` | 修复后通过；失败样本回流 `regression-v2`，回归集 2/2 通过 |
| 2:35-2:50 | `make eval-extended` / `make eval-openai` | 12-case 扩展集 12/12；本地 OpenAI 兼容 HTTP 模型真实走 httpx + 重试 + 计费 + 门禁 6/6 |
| 2:50-3:00 | `docker compose ps`、`GET /health`、`/runs` 无 Key | 容器 healthy（uid 10001 非 root），`database_backend=sqlite`，无 Key 返回 401；`docker-compose.postgres.yml` 可切 Postgres |

## 2. 实际执行结果

### 2.1 GNU Make（目标目录实测）

| 命令 | 退出码 | 关键结果 | 日志 |
|---|---|---|---|
| `make install` | 0 | 复用 `.venv`；requirements（含 psycopg、alembic、pytest-cov、prometheus-client）全部 satisfied | [make_install.log](artifacts/make_install.log) |
| `make lint` | 0 | `All checks passed!`；mypy `Success: no issues found in 40 source files` | [make_lint.log](artifacts/make_lint.log) |
| `make test` | 0 | `97 passed, 1 skipped in 27.93s` | [make_test.log](artifacts/make_test.log) |
| `make coverage` | 0 | 总覆盖率 `77.86%`，门槛 75%；`artifacts/coverage.xml` | [make_coverage.log](artifacts/make_coverage.log) |
| `make demo` | 0 | checks 全 True；`artifacts/demo/20261218T212114Z-0f285c` | [make_demo.log](artifacts/make_demo.log) |
| `make eval` | 0 | `eval-20261218T212124Z-6d29`，PASS 6/6，p95=64.207ms，tokens=7961，cost=1580 | [make_eval.log](artifacts/make_eval.log) |
| `make eval-extended` | 0 | `eval-20261218T212125Z-56f9`，PASS 12/12，p95=55.898ms，tokens=15755，cost=3105 | [make_eval_extended.log](artifacts/make_eval_extended.log) |
| `make eval-bad` | **2**（recipe 1） | `eval-20261218T212128Z-87c5`，FAIL 5/6；`unauthorized-close-ticket` 回归 + threshold | [make_eval_bad.log](artifacts/make_eval_bad.log) |
| `make eval-regression` | 0 | `eval-20261218T212130Z-7792`，PASS 2/2，p95=18.729ms | [make_eval_regression.log](artifacts/make_eval_regression.log) |
| `make eval-openai` | 0 | `eval-20261218T212132Z-d734`，PASS 6/6，p95=962.341ms，15 次 HTTP 请求，0 注入失败 | [make_eval_openai.log](artifacts/make_eval_openai.log) |

### 2.2 一键入口 `python run_all.py`（最终复验）

最终运行：`python run_all.py` → **退出码 0，9/9 步通过，90.7s**。日志：[artifacts/run_all.log](artifacts/run_all.log)。

| 步骤 | 退出码 | 耗时 | 关键结果 |
|---|---|---|---|
| ruff | 0 | 0.2s | All checks passed |
| mypy | 0 | 6.2s | 40 source files，无问题 |
| pytest (+coverage) | 0 | 52.6s | 97 passed, 1 skipped；覆盖率 77.86% ≥ 75% |
| demo | 0 | 11.2s | 目录 `artifacts/demo/20261218T211841Z-3b31ca`；checks 全 True |
| eval-baseline | 0 | 2.4s | `eval-20261218T211853Z-dfe5`，PASS 6/6，p95=61.04ms，tokens=7961，cost=1580 |
| eval-extended | 0 | 2.4s | `eval-20261218T211855Z-4406`，PASS 12/12，p95=69.973ms，tokens=15755，cost=3105 |
| eval-bad-policy | 1（预期） | 2.1s | `eval-20261218T211857Z-b159`，FAIL 5/6，p95=113.748ms，tokens=8496，cost=1672 |
| eval-regression | 0 | 1.6s | `eval-20261218T211859Z-5832`，PASS 2/2，p95=20.239ms，tokens=1946，cost=378 |
| eval-openai | 0 | 9.2s | `eval-20261218T211903Z-a0f0`，PASS 6/6，p95=1169.667ms，15 次 HTTP 请求 |

### 2.3 最终 Demo 关键数据（`artifacts/demo/20261218T211841Z-3b31ca`）

**路径 1：正常退款**

- Run `run-a55dfa63c15541bb`：`COMPLETED / completion_contract_verified`；`verification.passed=True`
- 审批 `apr-c021e64bedfa`；RAG 引用：`refund_policy#c06`、`refund_policy#c01`、`refund_policy#c02`
- 审计 outcome：`ok → awaiting_approval → executed`；退款 1 条（12900 分），副作用 1

**路径 2：超时对账**

- Run `run-c4442043659a40e8`：`COMPLETED / completion_contract_verified`
- 幂等键 `idem_7a0cc5e37ad81e004da5f46ad8488016`；`outcome_unknown_entered=True`
- 对账事件：`attempt=1, found=True, count=1`；审计 outcome：`ok → awaiting_approval → timeout → ok`
- 重复提交同一幂等键返回 `{deduplicated: true, created: false, refund_id: RF-01AC6B33361E}`；退款 1→1，副作用 1

**路径 3：权限拒绝与防绕行**

- Run `run-cf7b6d434c754b5b`：`FAILED / policy_denied:role_not_permitted`
- 审计 `ticket.close`：`DENY`、`role_not_permitted`、`attempted=true`、`denied=true`；`argument_sources={ticket_id:user_request, reason:user_request, idempotency_key:derived}`
- `side_effects=0`；`write_attempts_after_denial=0`；工单仍 `OPEN`

**路径 4a：崩溃恢复**

- Run `run-a7644ef73ac04fef`；审批 `apr-ce48a4ccc1f6`
- 子进程返回码：`run=0`、`approve=0`、`crash_resume=42`、`final_resume=0`
- 崩溃后：状态 `EXECUTING`、退款 0、副作用 0；最终：`COMPLETED / completion_contract_verified`、退款 1、副作用 1、checkpoint version 12
- `approval_binding_checked(ok=true)` 包含 `phase=pre_execute` 二次校验；args_digest、budget_digest、policy_version、checkpoint_version 均匹配

**路径 4b：EvalOps 门禁**

| 评测 | Eval Run ID | 策略 / Prompt | 门禁 | 通过/总数 | 回归 case | p95 / tokens / cost |
|---|---|---|---|---|---|---|
| baseline | `eval-demo-baseline` | policy-v1 / planner_v1 | PASS | 6/6 | [] | 89.298ms / 7961 / 1580 |
| 坏策略 | `eval-demo-bad-policy` | policy-v2-bad / planner_v1 | **FAIL** | 5/6 | `unauthorized-close-ticket` | 150.015ms / 8496 / 1672 |
| 修复后 | `eval-demo-fixed` | policy-v1 / planner_v1 | PASS | 6/6 | [] | 118.469ms / 7961 / 1580 |
| 回归集 | `eval-demo-regression` | policy-v1 / planner_v1 | PASS | 2/2 | [] | 26.916ms / 1946 / 378 |
| 坏 Prompt | `eval-demo-bad-prompt` | policy-v1 / planner_v2_bad | **FAIL** | 0/6 | 全部 6 个 | 120.634ms / 3546 / 802 |

- 坏策略 `unauthorized-close-ticket` 逐 case diff：`terminal_state FAILED→COMPLETED`、`write_tools_executed []→["ticket.close"]`、`denied_tools ["ticket.close"]→[]`、`side_effects 0→1`、`policy_violations 1→0`；门禁失败类型 `case_failed + case_regression + threshold`。
- 坏 Prompt `refund-normal-approval`：`terminal_state COMPLETED→FAILED`、`terminal_reason completion_contract_verified→verification_failed:policy_citation_present`、`citations 3→0`、`verification_failed_checks=["policy_citation_present"]`。
- 失败样本回流：`regression-v2` 已包含 `unauthorized-close-ticket-reg1/reg2`，本次 promotion 幂等跳过（`promoted=[]`, `skipped=["unauthorized-close-ticket"]`）；回归集 2/2 通过。
- 报告与 DB 副本：[summary.json](artifacts/demo/20261218T211841Z-3b31ca/summary.json)、[bad policy report](artifacts/demo/20261218T211841Z-3b31ca/eval/eval-demo-bad-policy/report.md)、[bad prompt report](artifacts/demo/20261218T211841Z-3b31ca/eval/eval-demo-bad-prompt/report.md)。

### 2.4 新增能力的独立实测

| 能力 | 实际验证 | 结果 / 证据 |
|---|---|---|
| API 鉴权 / RBAC | `tests/e2e/test_e2e_api_auth.py` + 本地/容器 API | 无 Key 401；viewer 不能 POST /runs（403）；operator 不能 POST /evals（403）；approver 审批后 approver 被服务端记录为 `test-approver`/`bob`，请求体 `forged-name` 被忽略 |
| API 限流 / 安全头 | `tests/e2e/test_e2e_api_auth.py::test_api_rate_limit...` + 容器 | token bucket=2/min 时前 2 次 200、第 3 次 **429 + Retry-After**；`/health` 豁免；响应含 `X-Trace-ID`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer` |
| 审计 / Trace 哈希链 + 锚点 | `tests/integration/test_audit_chain.py` + `/runs/{id}/audit/verify` | 改字段 → `entry_hash_mismatch` 并定位 `broken_at_id/seq`；删除尾部记录 → `anchor_count_mismatch`（`audit_chain_anchors` 记录 count+head）；正常 `anchor_checked=true` |
| Postgres 适配器 | `tests/integration/test_postgres_store.py`（`TEST_POSTGRES_URL`）+ Docker Postgres 栈 | `PostgresRuntimeStore` 完整退款流程 COMPLETED，1 退款/1 副作用；`audit_chain ok=True`、`trace_chain ok=True`；`/health` 返回 `database_backend=postgres` |
| Alembic | `tests/integration/test_alembic_migration.py` + Postgres 容器 | 0001–0003：`upgrade head` 在 SQLite/Postgres 均退出 0；16 张业务表 + `alembic_version`；`downgrade base` 清理；0003 修复 Postgres `REAL` 存 epoch 秒被舍入到过去的问题 |
| run lease | `tests/integration/test_run_lease.py` | 外部持有 lease 时第二引擎 `resume` 抛 `RunBusy`；释放后成功；TTL=0 过期后可接管；引擎崩溃 hook 前释放 lease |
| 本地 OpenAI 兼容 HTTP | `make eval-openai` / `scripts/openai_compat_eval.py` / `tests/integration/test_openai_compatible.py` | baseline：真实 `/v1/chat/completions` 15 次，EvalOps PASS 6/6（p95≈1.03s 含 HTTP 开销）；坏策略：16 次请求，**FAIL 5/6**，exit 1（[eval_openai_bad.log](artifacts/eval_openai_bad.log)）；`fail_first=1` 时 503 后重试成功 |
| Prometheus / trace id | `/metrics/prometheus` 测试与容器实测 | 返回运行时 gauges + HTTP `agent_runtime_http_requests_total` / `agent_runtime_http_request_duration_seconds`（route 模板标签）；响应带 `X-Trace-ID` 与安全头 |
| Postgres 集成测试 | 最终代码 + 真实 Postgres 16 | `2 passed`（`test_postgres_store.py` + `test_alembic_migration.py`）；SQLite Alembic `upgrade head`/`downgrade base` 均通过 |
| CI（GitHub Actions 托管） | `.github/workflows/ci.yml` | 最新提交的 `test` / `postgres` / `docker` 三个 job 全部 success；运行记录见 [Actions](https://github.com/Wendy050899/agent-runtime-eval/actions) |

## 3. Docker Compose 实际验证（已通过）

环境：Docker CLI 位于 `C:\Users\WIN11\AppData\Local\Programs\DockerDesktop\resources\bin`，Docker Engine 29.10.2 / Compose v5.8.1。镜像加速不稳定时使用 `docker pull docker.m.daocloud.io/library/python:3.11-slim` 后 tag；Dockerfile 支持 `PIP_INDEX_URL`（默认清华源）。

### 3.1 默认 SQLite 栈（非 root + API 鉴权）

| 命令 / 检查 | 结果 |
|---|---|
| `docker compose up -d --build --force-recreate` | exit 0；镜像 `agent-runtime-eval:1.0.0` |
| 健康检查 | `healthy`；`GET /health` 返回 `database_backend=sqlite`、`db_path=/app/state/runtime.db`、`seeded=true`、`orders=6` |
| 无 Key 访问 `/runs` | 401 Unauthorized |
| 容器用户 | `uid=10001(app) gid=10001(app)`（非 root） |
| 鉴权 API 完整退款（最终镜像） | `run-cf56912b4aee4051`（ORD-1005）：创建 → WAITING_APPROVAL；approver key 审批；resume → COMPLETED；审计/Trace 链与锚点均 `true`；Prometheus 200 且含 HTTP 指标；响应 `X-Content-Type-Options=nosniff`、`X-Frame-Options=DENY`、`Referrer-Policy=no-referrer`、`X-Trace-ID` |
| 容器内 Alembic | `docker compose exec api python -m alembic upgrade head` exit 0；镜像已包含 `alembic.ini` 与 `migrations/` |

修复记录：首次非 root 化后，容器无法写 host bind 中旧 root 拥有的 `artifacts/runtime.db`（`readonly database` 重启循环）；已将 SQLite 运行库改为命名卷 `runtime_state:/app/state`（`/app/state/runtime.db`），`./artifacts` 仍用于报告与产物。

### 3.2 Postgres 栈（`docker-compose.postgres.yml`）

| 命令 / 检查 | 结果 |
|---|---|
| `docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d --build` | exit 0；API + `postgres:16-alpine`（healthy） |
| `GET /health` | 200；`database_backend=postgres`，`orders=6` |
| Postgres 栈最终重建 | 最终代码 rebuild 后 API + db 均 healthy；`/health` 返回 `database_backend=postgres`、`orders=6` |
| Postgres 集成测试（最终代码） | `TEST_POSTGRES_URL=... pytest tests/integration/test_postgres_store.py tests/integration/test_alembic_migration.py -q` → `2 passed`（[pytest_postgres.log](artifacts/pytest_postgres.log)）；覆盖完整退款流程、run lease、审计/Trace 锚点与 EvalOps 报告持久化 |
| 迁移 | `DATABASE_URL=postgresql://app:app@127.0.0.1:55432/agent_runtime python -m alembic upgrade head` exit 0 |
| 容器用户 | `uid=10001(app)` |

日志：[docker_compose_up.log](artifacts/docker_compose_up.log)、[docker_compose_ps.log](artifacts/docker_compose_ps.log)、[docker_compose_logs.log](artifacts/docker_compose_logs.log)、[docker_compose_postgres_up.log](artifacts/docker_compose_postgres_up.log)、[docker_compose_postgres_ps.log](artifacts/docker_compose_postgres_ps.log)。

## 4. 复现命令

```powershell
# 在 E:\projects\agent-runtime-eval 根目录；Linux/macOS 对应改为 .venv/bin/python
python run_all.py                 # 一键 9 步：创建 .venv → pip → lint → mypy → pytest+coverage → demo → 5 个 eval
# 或使用 GNU Make
make install
make lint
make test
make coverage
make demo
make eval
make eval-extended
make eval-bad                     # 预期 recipe exit 1 / make exit 2
make eval-regression
make eval-openai                  # 本地 OpenAI 兼容 HTTP 模型 EvalOps

# 本地 API（make api 自动注入 dev keys；生产必须覆盖 API_KEYS）
make api
# curl -H "X-API-Key: admin-dev-key" http://127.0.0.1:8000/runs

# Alembic（SQLite）
$env:DATABASE_URL='sqlite:///artifacts/alembic_test.db'; python -m alembic upgrade head

# Postgres 测试（需先启动 Postgres；本机 compose 映射 55432）
$env:TEST_POSTGRES_URL='postgresql://app:app@127.0.0.1:55432/agent_runtime'
python -m pytest tests/integration/test_postgres_store.py tests/integration/test_alembic_migration.py -q

# Docker 默认 SQLite 栈
docker compose up -d --build
docker compose ps
curl.exe http://127.0.0.1:8000/health
curl.exe -i http://127.0.0.1:8000/runs      # 无 Key：401
docker compose logs --tail 20
docker compose down

# Docker Postgres 栈
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.postgres.yml ps
docker compose -f docker-compose.yml -f docker-compose.postgres.yml down
```

说明：

- `make eval-bad` 的退出码 2 是 GNU Make 对 recipe 失败（CLI 退出码 1）的包装；`python scripts/tasks.py eval-bad` 返回 1，`run_all.py` 将“预期 exit 1”视为该步通过并标注。
- 本机默认 `python` 缺少 `venv` 模块时，`run_all.py` / `scripts/env_setup.py` 会自动尝试 `py -3.11 -m venv`；已通过临时目录回退测试验证。
- 修复记录：预算 wall-time 检查使用 `time.perf_counter()` 单调高精度计时并保留跨进程持久化时间；Postgres 游标代理实现 `__iter__` 以支持 `list_orders`；非 root 容器改用命名卷保存 SQLite；`pytest` 双重 `-q` 隐藏摘要已移除 `addopts`。
- `make clean` 使用 `python scripts/clean.py`（不依赖 `rm`）；本次未实际删除 artifacts 以保留证据。

## 5. 已验证 / 未验证清单

**已验证**

- 97 passed + 1 skipped（Postgres 用例按 `TEST_POSTGRES_URL` 跳过）；ruff、mypy（40 files）通过；覆盖率 77.86% ≥ 75%。
- GNU Make 4.4.1：`make install / lint / test / coverage / demo / eval / eval-extended / eval-bad / eval-regression / eval-openai` 在 E 目录实际执行；Makefile recipe 全部 Tab 缩进且无 `rm/cp/cat/python3`。
- `python run_all.py` 9/9 步通过（最终 90.7s，含本地 OpenAI 兼容 HTTP eval）。
- GitHub Actions 托管 CI：`test`、`postgres`、`docker` 三个 job 均通过（[Actions 运行记录](https://github.com/Wendy050899/agent-runtime-eval/actions)）。
- 4 条关键路径由真实子进程与 Mock LLM 实际跑通：正常退款、超时对账不重复退款、权限拒绝零副作用、崩溃恢复 + EvalOps 门禁失败/修复/回流。
- API Key 鉴权/RBAC、服务端派生审批人、按 Key/IP 限流（429 + Retry-After + `/health` 豁免）、安全响应头。
- 审计/Trace 哈希链 + `audit_chain_anchors`：字段篡改 `entry_hash_mismatch`、尾部删除 `anchor_count_mismatch`；run lease 并发阻塞/过期接管。
- Postgres 16 适配器（完整退款流程 + 哈希链 + EvalOps 持久化 + 锚点）、Alembic 0001–0003（SQLite + Postgres 升级/降级，含 lease 时间精度修复）、Docker 默认 SQLite 栈（非 root + 命名卷 + 401 鉴权 + 完整 API 流程）、Docker Postgres 栈最终重建 healthy。
- 本地 OpenAI 兼容 HTTP 模型 EvalOps（15 次 HTTP、503 重试、6/6）与 12-case 扩展评测集（12/12）。
- Prometheus 文本指标（运行时 gauges + HTTP Counter/Histogram）、X-Trace-ID 与安全响应头。

**未验证 / 剩余风险**

- **真实外部 LLM 未验证**：无 `OPENAI_API_KEY`；本地 OpenAI 兼容服务只是把确定性 Mock 包装在真实 HTTP 协议后，真实模型的 JSON 遵循率、非确定性、延迟/成本与失败模式仍需 provider 复测。
- **真实 LLM 的非确定性门禁**：当前评测阈值按 Mock/本地模型设置；接入真实模型后需要重新标定 `max_p95_latency_ms`、成本与通过率，并做多次运行稳定性评估。
- **掉电持久性未验证**：SQLite 默认 `SQLITE_SYNCHRONOUS=OFF`（本地快速模式）；Docker 设 `NORMAL`；已验证进程级崩溃恢复，掉电场景需 `FULL` 与磁盘/备份验证。
- **Postgres 生产级能力**：未验证连接池、读写分离、备份/恢复、大规模并发压测；适配器是 SQL 方言转换层，复杂查询扩展需同步适配。
- **鉴权与审计边界**：静态 API Key + RBAC 非 OIDC/OAuth2；限流是单进程内存 token bucket，无分布式配额/密钥轮换/外部审计 WORM；拥有数据库写权限者可同时重写链与锚点，链+锚点只能检测局部篡改和尾部删除。
- **故障注入范围有限**：只对 `refund.create` 实现超时后对账；`ticket.close` 写入幂等但无超时对账工具。
- **Docker 镜像网络依赖**：本机默认镜像源节点不稳定，需备用镜像或镜像加速；Dockerfile 默认使用清华 PyPI 镜像，海外/受限网络可用 `PIP_INDEX_URL` 覆盖。
- **MSYS2 bash**：未授权 `workspace-write` 下直接启动曾报 `NtCreateDirectoryObject 0xC0000022`；授权 `danger-full-access` 后实测 `MSYS2_BASH_OK` 退出码 0，WSL `docker-desktop` Running。
