# agent-runtime-eval · 项目介绍（HR 速览版）

> 一句话定位：**面向企业工单 / 售后退款场景的可信 Agent 运行时与 EvalOps 评测门禁平台**——解决「LLM Agent 敢不敢写生产数据、出问题能不能查、改策略会不会回归」的核心问题。

[![GitHub](https://img.shields.io/badge/GitHub-Wendy050899/agent-runtime-eval-181717?logo=github)](https://github.com/Wendy050899/agent-runtime-eval)
[![Live Demo](https://img.shields.io/badge/▶%20Live%20Demo-可视化大屏-22D3EE)](https://wendy050899.github.io/agent-runtime-eval/)
[![Guide](https://img.shields.io/badge/📘-项目详解（图表版）-818CF8)](https://wendy050899.github.io/agent-runtime-eval/guide.html)

| 入口 | 链接 |
|---|---|
| 🖥️ 可视化大屏 | https://wendy050899.github.io/agent-runtime-eval/ |
| 📘 项目详解（图表版） | https://wendy050899.github.io/agent-runtime-eval/guide.html |
| 📄 一页读懂（网页版） | https://wendy050899.github.io/agent-runtime-eval/intro.html |
| 💻 GitHub 仓库 | https://github.com/Wendy050899/agent-runtime-eval |

---

## 📊 30 秒数字速览

| 维度 | 数据 |
|---|---|
| 应用代码 | **7,847 行 / 40 个文件 / 10 个模块**（另有测试 2,521 行、文档 984 行） |
| 自动化测试 | **97 passed / 1 skipped**，15 个测试文件，行覆盖率 **77.86%**（2,782 / 3,573 行，门槛 75%） |
| 一键流水线 | `python run_all.py` **9/9 步通过**（lint → mypy → 覆盖率 → demo → 多套 eval 门禁，约 90.7s） |
| 评测门禁 | baseline **6/6** · extended **12/12** · 坏策略 **5/6 被拦截** · 坏 Prompt **0/6 被拦截** · 回归 **2/2** |
| 关键路径 | 正常退款 / 超时对账 / 权限拒绝 / 崩溃恢复（退出码 0/0/42/0 → 最终 COMPLETED，checkpoint v12） |
| 工程化 | CI **3/3 job 通过**（test / postgres / docker）；Docker 非 root；SQLite + PostgreSQL 16 + Alembic 0001–0003 |
| 安全与可观测 | API Key + 四级 RBAC、429 限流、审计 SHA-256 哈希链 + 锚点、Prometheus 指标、X-Trace-ID |

---

## 1. 背景与问题：为什么这件事难

企业让 Agent 落地，真正的难点不是「能不能调通 LLM」，而是**敢不敢让它写业务数据**。

| # | 现实风险 | 常见 Demo 的做法 | 后果 |
|---|---|---|---|
| 1 | **越权写 / 绕过审批** | 把工具直接交给模型，靠 Prompt 约束 | 模型可以换个工具把事做了，审批形同虚设 |
| 2 | **超时导致重复退款** | 超时即重试 | 一笔退款变成两笔，资金损失 |
| 3 | **崩溃丢状态 / 半写** | 进程重启后重新跑一遍 | 要么丢单，要么重复写 |
| 4 | **策略 / Prompt 变更回归** | 改完只靠人工抽查几条 | 今天改好一个 case，明天悄悄弄坏另一个 |
| 5 | **审计不可信** | 只打普通日志 | 事后无法证明「到底执行了什么」，日志还能被改 |
| 6 | **并发重复执行 / 滥用** | 不做鉴权与限流 | 多实例同时 resume，或接口被刷爆 |

> 一句话：**让 Agent 能跑很容易，让 Agent 写的数据可信很难。** 这个项目就是围绕「可信」构建的一套可验证闭环。

---

## 2. 目标与约束

**目标**：把不可信的 LLM 放进一个确定性的、可验证的运行时里——让每一次写操作都经过「策略检查 → 审批 → 幂等账本 → 独立验收 → 审计落链」，并让「改策略 / 改 Prompt 是否变坏」由自动化门禁回答。

**约束与设计原则**

- 默认**确定性 Mock LLM**，无需任何 API Key 即可一键跑通全部测试、演示与评测；
- 同时支持**本地 OpenAI 兼容 HTTP** 模型路径（已实际验证）；
- 全部核心路径必须**可测试、可审计、可复现**；
- 不引入黑盒 Agent 框架，核心逻辑可控、可解释；
- 本地单机可用（SQLite），同时兼容 **PostgreSQL 16**；
- 提供 API / CLI / 评测三种入口；
- 有一键复现入口 `python run_all.py` 与完整证据产物（`artifacts/`）。

**门禁阈值（`data/eval/gate-config.json`，gate-v1）**

| 指标 | 阈值 |
|---|---|
| 通过率 `min_pass_rate` | 1.0（100%） |
| P95 延迟 `max_p95_latency_ms` | 3,000 ms |
| 成本 `max_total_cost_micros` | 300,000 |
| Token 总量 `max_total_tokens` | 60,000 |
| 新增失败 `forbid_new_failures` | true（任何 pass → fail 立即拦截） |
| 策略绕行 `forbid_bypass` | true（出现绕过即拦截） |
| 代码覆盖率（`make coverage`） | ≥ 75% |

---

## 3. 方案与架构

### 3.1 分层架构

```text
┌──────────────────────────────────────────────────────────────────────────┐
│  接入层      FastAPI（15 个路由） · Typer CLI · EvalRunner               │
│              鉴权 RBAC · 限流 429 · X-Trace-ID · /metrics                │
├──────────────────────────────────────────────────────────────────────────┤
│  运行时      RuntimeEngine：显式状态机 · 预算/超时/取消 · Checkpoint      │
│              审批契约 · 幂等对账 · run lease · 崩溃恢复                   │
├──────────────────────────────────────────────────────────────────────────┤
│  规划层      Planner（结构化动作，不直接写）· LLM 客户端（Mock / HTTP）   │
├──────────────────────────────────────────────────────────────────────────┤
│  策略与工具  ToolRegistry · policy_check（默认 deny）· 审批闸门          │
│              5 个业务工具：policy.search / refund.status / order.get /   │
│              refund.create / ticket.close                                 │
├──────────────────────────────────────────────────────────────────────────┤
│  可靠性      idem_<sha256> 幂等账本 · OUTCOME_UNKNOWN · 重复提交拦截      │
│              独立 Verifier：直接读业务账本判定终态（Completion Contract） │
├──────────────────────────────────────────────────────────────────────────┤
│  评测        EvalOps：manifest+digest 版本化 · 逐 case 隔离 DB ·         │
│              baseline diff · 失败回流 regression · 门禁判定               │
├──────────────────────────────────────────────────────────────────────────┤
│  存储与观测  SQLite / PostgreSQL 16（16 张表）+ Alembic 0001–0003 ·      │
│              structlog · Prometheus · 审计哈希链 + 锚点                   │
└──────────────────────────────────────────────────────────────────────────┘
```

### 3.2 一次退款请求的 13 步

客户端 → FastAPI → RuntimeEngine → Planner → Policy+Tools → Verifier/Store：

1. 提交退款请求；2. 鉴权 + RBAC + 限流 → 创建运行（CREATED）；3. 规划；4. Planner 返回结构化动作；5. 策略检查读工具 `policy.search` → ALLOW → 检索政策；6. 政策引用写入 Trace；7. 写工具 `refund.create` 策略检查 → REQUIRE_APPROVAL；8. 持久化审批绑定；9. 审批通过（approver 服务端派生）；10. resume 逐项校验审批绑定 → EXECUTING；11. 写退款并记账（幂等键 + 副作用 1）；12. 独立 Verifier 读账本验收 → COMPLETED；13. 审计 / Trace 哈希链 + Prometheus 指标。

### 3.3 六大核心机制

| 机制 | 做法 | 解决什么 |
|---|---|---|
| **显式状态机** | 9 个状态、22 条合法迁移，表外迁移抛 `InvalidTransition`，终态不可复活 | 非法状态流转 |
| **审批契约** | 挂起前持久化绑定：`args_digest`、`policy_version`、`prompt_version`、`checkpoint_version`、预算快照摘要、幂等键；恢复前逐项校验 | 审批被伪造 / 参数被替换 |
| **幂等与对账** | `idem_<sha256[:32]>` 唯一键；超时进 `OUTCOME_UNKNOWN`；先查账本再决定是否重试；重复提交返回 `deduplicated=true / created=false` | 重复退款 |
| **策略防绕行** | 所有工具执行前确定性 `policy_check`（默认 deny）；写工具被拒后运行立即 FAILED，不能换工具绕过 | 越权写 / 绕过审批 |
| **审计哈希链 + 锚点** | `tool_audits` / `trace_events` 每条含 prev_hash + entry_hash；锚点表记录 count + head | 事后篡改与尾部删除 |
| **独立 Verifier** | 不信任 Planner 自述，直接读业务账本核对终态（Completion Contract） | 「模型说做完了」不可信 |

### 3.4 EvalOps 评测门禁

- **数据集版本化**：`baseline(eval-v1, 6 cases)`、`extended(eval-v2, 12 cases)`、`regression(regression-v2, 2 cases)`，每个 manifest 带 digest；
- **逐 case 隔离**：每条 case 独立 SQLite + 固定快照，互不污染；
- **门禁判定**：通过率 / P95 / Token / 成本阈值 + `forbid_new_failures` + `forbid_bypass`；
- **baseline diff**：与基线逐 case 对比，输出 `terminal_state`、写工具、副作用、policy violations 等差异；
- **失败回流**：失败 case 可 promote 进 regression 数据集，新版本回归门禁通过后才算闭环。

---

## 4. 个人贡献

> 本项目由本人独立完成从 0 到 1 的需求定义、架构设计、编码实现、测试验证、CI 与文档可视化。

| 领域 | 具体工作 |
|---|---|
| **需求与架构** | 定义可信运行时边界与 6 类风险模型；拆分 10 个模块；设计状态机 / 审批 / 幂等 / 验收 / 门禁的整体契约 |
| **运行时核心** | 实现显式状态机、预算 / 超时 / 取消、Checkpoint 与恢复、审批契约、幂等对账、run lease；`runtime` 包 2,743 行 |
| **安全与可靠性** | 确定性策略引擎（allow / deny / require_approval + 约束）、API Key + 四级 RBAC、按 Key/IP token bucket 限流、审计哈希链 + 锚点 |
| **EvalOps** | 数据集 manifest + digest、逐 case 隔离库、baseline diff、门禁、promotion 回流；`eval` 包 995 行 |
| **工程化** | pytest 97 用例 + 覆盖率门禁、ruff、mypy、Alembic 0001–0003、SQLite / PostgreSQL 适配、Docker 非 root、GitHub Actions 3 job、一键 `run_all.py` |
| **文档与可视化** | README / ARCHITECTURE / DEMO / EVALUATION 四篇文档；在线可视化大屏（`showcase.html`）、图表详解（`guide.html`）、本介绍页；GitHub Pages 部署 |

---

## 5. 难点与取舍

| 难点 | 选择 | 为什么 / 代价 |
|---|---|---|
| 用不用现成 Agent 框架 | **手写受控运行时**（Planner / Executor / Verifier 分离） | 可控、可测、无黑盒，能精确验证「拒绝后不能换工具」；代价是代码量更大 |
| 怎么保证可复现 | **默认 Mock LLM，确定性输出** | CI 稳定、无 Key 可跑、结果可逐字节复现；代价是真实模型能力未覆盖 → 用本地 OpenAI 兼容 HTTP 补验 |
| 双数据库 | **SQLite 默认 + PostgreSQL 适配器** | 一套 `RuntimeStore` 代码路径，本地零依赖；代价是 SQL 方言转换层与部分差异处理 |
| 并发恢复 | **run lease 原子抢占 + TTL** | 单机 / 单实例足够，实现简单；代价是没有分布式任务队列，崩溃后需外部 resume |
| 限流 | **进程内 token bucket** | 满足单实例与演示；代价是多副本不共享，需要外部网关 / Redis |
| 审计防篡改 | **哈希链 + 锚点** | 能检测库内字段篡改与尾部删除；代价是无法防同时重写链和锚点的数据库管理员 |
| 政策检索 | **纯 Python BM25（CJK 单字 + 二元组）** | 小语料、离线、确定性、可解释；代价是无 embedding 语义召回 |
| 评测集规模 | **12 cases 聚焦高风险路径** | 覆盖越权、超时、审批、预算、边界金额等关键风险；代价是缺少更大规模与对抗样本 |
| 前端展示 | **静态真实数据快照** | 离线可看、GitHub Pages 可托管；代价是不接实时 `/metrics` |

---

## 6. 结果与评估（可验证）

### 6.1 基线对照（同一数据集与门禁的受控实验）

| 实验 | 策略 / Prompt | 数据集 | 通过 | P95 | 门禁 | 说明 |
|---|---|---|---|---|---|---|
| baseline | policy-v1 / planner_v1 | eval-v1（6） | **6/6** | 58.9 ms | ✅ PASS | 基线 |
| bad-policy | **policy-v2-bad** / planner_v1 | eval-v1（6） | **5/6** | 105.1 ms | ❌ FAIL | 抓到 `ticket.close` 越权被放开（`unauthorized-close-ticket` 失败） |
| bad-prompt | policy-v1 / **bad_prompt** | eval-v1（6） | **0/6** | 60.5 ms | ❌ FAIL | 抓到规划失效 |
| fixed | policy-v1 / planner_v1 | eval-v1（6） | **6/6** | 61.4 ms | ✅ PASS | 修复后恢复 |
| extended | policy-v1 / planner_v1 | eval-v2（12） | **12/12** | 55.9 ms | ✅ PASS | 扩展到 12 个用例 |
| regression | policy-v1 / planner_v1 | regression-v2（2） | **2/2** | 14.1 ms | ✅ PASS | 失败样本回流后的回归集 |
| openai-compat | 本地 OpenAI 兼容 HTTP | eval-v1（6） | **6/6** | 962.3 ms | ✅ PASS | 15 次真实 HTTP 请求，验证了模型接入路径 |

**结论**：坏策略 / 坏 Prompt 都会被门禁拦截（5/6、0/6），修复后恢复 6/6；失败样本进入回归集后 2/2 通过——形成「发现 → 拦截 → 修复 → 回归」的闭环。

### 6.2 四条关键路径的真实证据

| 路径 | run_id | 终态 | 关键证据 |
|---|---|---|---|
| 正常退款 | `run-56dc2cfaddee45e0` | COMPLETED | 审批 `apr-14047957e74b`；退款 1 笔；副作用 1；3 步 |
| 超时对账 | `run-2b7129fa1bd54926` | COMPLETED | 进入 `OUTCOME_UNKNOWN`；幂等键 `idem_7b489dd3ff4f2aa473628cb98511183c`；重复提交 `deduplicated=true / created=false`；退款 1 → 1 |
| 权限拒绝 | `run-8737abfcae794900` | FAILED | `policy_denied:role_not_permitted`；写尝试 0；副作用 0；工单保持 OPEN |
| 崩溃恢复 | `run-9c240373b8214171` | COMPLETED | 子进程退出码 **0 / 0 / 42 / 0**；崩溃后退款 0、副作用 0；恢复后退款 1、副作用 1；checkpoint **v12**；审批 `apr-7b393e07ea9a` |

### 6.3 测试与 CI

- `pytest`：**97 passed / 1 skipped**；15 个测试文件、64 个测试函数（参数化展开 97 个用例）；
- 覆盖率：**77.86%**（2,782 / 3,573 行）；模块覆盖率：domain 97.4%、rag 96.7%、agents 95.7%、core 94.4%、api 93.8%、policy 92.8%、eval 92.4%、tools 85.6%、runtime 78.5%、cli 24.4%（CLI 经子进程运行，统计口径限制）；
- 一键流水线：`python run_all.py` **9/9 步通过**，约 **90.7 s**（Windows 11 本地）；
- CI：GitHub Actions 三个 job 全部 success —— `test`（run_all）、`postgres`（Postgres 16 + Alembic + 集成测试）、`docker`（compose 启动 + healthy + `/health`）。

### 6.4 规模与工程指标

| 指标 | 数值 |
|---|---|
| 应用代码 | 7,847 行 / 40 文件 / 10 模块 |
| 测试代码 | 2,521 行 / 15 文件 |
| 文档 | 4 篇 / 984 行（README · ARCHITECTURE · DEMO · EVALUATION） |
| 数据表 | 16 张（SQLite / PostgreSQL） |
| API 路由 | 15 个 |
| 业务工具 | 5 个 |
| 运行状态 / 合法迁移 | 9 个 / 22 条 |
| 策略规则 | 6 条 + 默认 deny |
| 数据库迁移 | Alembic 3 个（0001–0003） |

---

## 7. 反思与改进

**局限（如实说明）**

- 真实外部 LLM（OpenAI 等）**未验证**：目前只验证了本地 OpenAI 兼容 HTTP；非确定性、成本与延迟阈值需用真实 provider 复测；
- 单机 / 单进程假设：限流与 lease 不跨副本，没有任务队列与多租户；
- 评测集规模 12 cases，缺少对抗样本、变异测试、模糊测试与长稳压测；
- 业务工具与账本在同一数据库内模拟，故障注入仅覆盖 `refund.create` 超时；
- RAG 为纯 BM25，无 embedding 语义召回；
- Docker 本机未实际启动容器验证（由 CI docker job 覆盖）；
- 前端为静态数据快照，未接实时 `/metrics`。

**下一步（按性价比排序）**

1. 接入真实 LLM 跑 EvalOps：同数据集多次运行，报告 pass@k、方差、成本分布与坏 Prompt 拦截率；
2. 并发压测：100–1,000 并发 runs，给出 QPS、P50/P95 与「重复退款 0 笔」的证据；
3. 引入 outbox + worker 调度，验证多副本下 lease 接管不重复执行；
4. 评测集扩展到 50–100 cases（红队 Prompt、异常参数、金额边界、策略边界）；
5. 大屏接入 `/metrics` 与 `/runs` API，变成活监控；
6. 补 OpenTelemetry 链路追踪与告警。

---

## 8. 一分钟复现

```bash
git clone https://github.com/Wendy050899/agent-runtime-eval.git
cd agent-runtime-eval
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

python run_all.py      # 一键流水线：lint → mypy → 覆盖率 → demo → 多套 eval 门禁
make demo              # 四条关键路径演示
make eval              # EvalOps 基线门禁
make eval-extended     # 12-case 扩展评测
make eval-bad          # 坏策略拦截演示
make coverage          # 覆盖率报告
```

## 9. 项目结构

```text
agent-runtime-eval/
├── app/
│   ├── agents/      Planner · LLM 客户端 · Verifier
│   ├── api/         FastAPI · 鉴权 RBAC · 限流 · schema
│   ├── cli/         命令行入口与演示编排
│   ├── domain/      领域模型 · 枚举 · 错误 · canonical
│   ├── eval/        EvalOps：数据集 · 运行器 · 门禁
│   ├── policy/      确定性策略引擎
│   ├── rag/         BM25 政策检索
│   ├── runtime/     引擎 · 存储 · 状态机 · Postgres 适配
│   └── tools/       工具注册表与业务工具
├── tests/           unit / integration / e2e（97 用例）
├── data/            策略 · 评测集 · 快照 · 种子数据
├── migrations/      Alembic 0001–0003
├── artifacts/       演示与评测的真实产物（报告、DB、日志）
├── scripts/         环境 · 数据 · 假 OpenAI 服务 · 任务
├── showcase.html    可视化大屏（Pages）
├── guide.html       项目详解 · 图表版（Pages）
├── intro.html       项目介绍 · HR 速览（Pages）
├── ARCHITECTURE.md / DEMO.md / EVALUATION.md / README.md
├── run_all.py       一键流水线
└── Makefile         17 个目标
```

## 10. 相关文档

- [README.md](README.md)：总览、能力表、配置、假设与边界
- [ARCHITECTURE.md](ARCHITECTURE.md)：状态机、审批契约、幂等对账、策略、Verifier、EvalOps 设计细节
- [DEMO.md](DEMO.md)：4 条关键路径的实际运行证据与复现步骤
- [EVALUATION.md](EVALUATION.md)：评测集、门禁规则、diff 结构、失败样本回流

---

> **一句话总结**：这个项目不是「调 API 的 Agent Demo」，而是一套把 Agent 写操作变成**可约束、可对账、可验收、可回归**的工程闭环——用 97 个测试、7 套评测运行和 4 条真实演示路径来证明它确实跑得通。
