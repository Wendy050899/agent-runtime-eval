# 架构设计：agent-runtime-eval

本文档描述实际落盘的实现，而不是目标架构。所有模块都在 `app/` 下，测试在 `tests/` 下。

## 1. 组件与依赖方向

```
app/api, app/cli, app/eval.runner
        │
        ▼
app/runtime.engine ──────────────▶ app/agents.planner ──▶ app/agents.llm ──▶ (mock | OpenAI-compatible HTTP)
        │                                   │
        │                                   └─▶ app/agents.prompts（版本化 Prompt）
        ├─▶ app/tools.registry ──▶ app/policy.engine（确定性）
        │        │                      │
        │        │                      └─▶ argument_sources / facts（订单、工单）
        │        └─▶ app/tools.business ──▶ app/rag.retriever / app/runtime.store（业务表）
        ├─▶ app/agents.verifier（独立读取业务表 + KB）
        └─▶ app/runtime.store（SQLite：runs / checkpoints / approvals / audits / trace / eval）
```

- 依赖是单向的；`app/agents/__init__.py`、`app/runtime/__init__.py`、`app/tools/__init__.py`、`app/eval/__init__.py` 不 eager import，避免循环依赖。
- `ToolRegistry` 是工具执行的**唯一入口**：规划阶段 preflight 调 `prepare()`；执行阶段 `execute()` 再次调用 `policy_check`（防御 TOCTOU / 绕过）。
- Planner 不持有工具，只返回 JSON 动作；Verifier 不调用工具，只读 store。

## 2. 显式状态机

定义：`app/domain/enums.py`、`app/runtime/state_machine.py`；驱动：`app/runtime/engine.py`。

| From | 允许的 To |
|---|---|
| `CREATED` | `PLANNING`, `FAILED`, `CANCELLED` |
| `PLANNING` | `WAITING_APPROVAL`, `EXECUTING`, `VERIFYING`, `FAILED`, `CANCELLED` |
| `WAITING_APPROVAL` | `EXECUTING`, `FAILED`, `CANCELLED` |
| `EXECUTING` | `PLANNING`, `OUTCOME_UNKNOWN`, `FAILED`, `CANCELLED` |
| `OUTCOME_UNKNOWN` | `PLANNING`, `EXECUTING`, `FAILED`, `CANCELLED` |
| `VERIFYING` | `COMPLETED`, `FAILED`, `CANCELLED` |
| `COMPLETED` / `FAILED` / `CANCELLED` | ∅（不可复活） |

非法迁移由 `assert_transition()` 抛出 `InvalidTransition`；`ALLOWED_TRANSITIONS` 是唯一事实来源，单测参数化覆盖允许与禁止组合。

### 2.1 驱动语义

- `create_run()`：生成 `run_id`、解析预算、写入 `runs/checkpoints`（version 1，`CREATED`）、写入故障注入行、记录 `run_created`，再迁移到 `PLANNING`（version 2）。
- `run_until_blocked()`：循环 `step()` 直到终态或 `WAITING_APPROVAL`；循环上限 200 防死循环。
- `step()`：先检查墙钟/Token/成本预算；按状态分派：
  - `PLANNING`：检查 `steps >= max_steps`；调 `LLMPlanner.next_action()`；累计 Token/成本/步数并写 `llm_calls`；记录 `plan_action`。
    - `finish` → 追加 observation → `VERIFYING`（不直接 COMPLETED）。
    - `tool_call` → `registry.prepare()` → preflight 策略：
      - `DENY`：写 denied 审计 + `tool_denied` 事件 → `FAILED:policy_denied:<reason>`，**不再调用 Planner**。
      - `REQUIRE_APPROVAL`：构造并持久化 `ApprovalRecord`（绑定见 §3）→ 写 `awaiting_approval` 审计 → `WAITING_APPROVAL`。
      - `ALLOW`：写入 `pending_action` → `EXECUTING`。
  - `EXECUTING`：若 `pending_action.requires_approval`，重新校验审批绑定；调用 `registry.execute()`；处理 success / denied / timeout / error：
    - success：累计 `write_calls`、记录 `write_idempotency_keys`、policy.search 时写入 citations；回 `PLANNING`。
    - denied：清空 pending → `FAILED:policy_denied:<reason>`。
    - timeout：保存 `unknown_call = pending_action`、`outcome_unknown_entered=True` → `OUTCOME_UNKNOWN`。
    - error：`FAILED:tool_error:...`。
  - `OUTCOME_UNKNOWN`：用 `role=system` 调用只读工具 `refund.status`（参数只有幂等键，来源 `derived`）：
    - `found=true`：记录 `reconciliation` 事件 → 把该写幂等键加入 `write_idempotency_keys` → `PLANNING`（后续 Planner 看到写成功 → finish → Verifier）。
    - `found=false` 且 `reconcile_attempts <= max_write_retries`：把原 `unknown_call` 原样放回 `pending_action`（同一参数、同一幂等键、同一审批）→ `EXECUTING`。
    - `found=false` 且超过重试预算：`FAILED:outcome_not_committed_after_retries`（已确认未提交，零副作用）。
    - 对账工具异常：`reconcile_errors` 累加，达到 `max_reconcile_errors` → `FAILED:reconciliation_unavailable`（保留“结果未知”语义，不伪造成功）。
  - `VERIFYING`：调用 `IndependentVerifier.verify()`；`passed` → `COMPLETED:completion_contract_verified`，否则 `FAILED:verification_failed:<failed_checks>`。
- 每次迁移/保存都会递增 `version`，`checkpoints(run_id, version)` 保留历史；`runs.checkpoint_json` 是最新态。

## 3. 审批契约（Approval Contract）

模型：`ApprovalRecord`（`app/domain/models.py`）；创建/校验：`RuntimeEngine._step_planning()` / `_validate_approval_binding()`；二次校验：`ToolRegistry._validate_approval()`。

挂起前绑定字段：

| 字段 | 作用 |
|---|---|
| `approval_id` / `run_id` / `tool_name` | 绑定运行与工具 |
| `args` + `args_digest = sha256(canonical_json(args))` | 绑定完整参数（含 `idempotency_key`） |
| `argument_sources` | 审批时展示参数来源 |
| `idempotency_key` | 审批与业务幂等键绑定 |
| `policy_version` | 策略版本；策略变更使审批失效 |
| `prompt_version` | Prompt 版本 |
| `checkpoint_version` | 挂起时 run 的版本号（`cp.version + 1`，与 `WAITING_APPROVAL` 持久化版本一致） |
| `budget_snapshot` + `budget_digest` | `max_steps/max_tokens/max_cost_micros/max_duration_seconds` 与 `steps_used/tokens_used/cost_micros_used` |

### 3.1 挂起与审批

- `WAITING_APPROVAL` 之前先 `create_approval()`，再迁移并保存 run，保证外部看到等待态时审批记录已存在。
- `decide_approval()` 只允许 `PENDING` → `APPROVED` / `REJECTED`；只写审批表与 `approval_decided` 事件，**不执行工具**。
- 同一审批不可重复决定；非 `WAITING_APPROVAL` 状态拒绝决定。

### 3.2 恢复校验顺序

`resume(run_id)`：

1. 写 `run_resumed` 事件。
2. `WAITING_APPROVAL`：
   - 无审批 → `FAILED:approval_binding_mismatch:approval_missing`。
   - `REJECTED` → `FAILED:approval_rejected`。
   - 仍 `PENDING` → no-op，返回等待态。
   - `APPROVED` → `_validate_approval_binding(..., check_checkpoint_version=True)`，按以下顺序返回首个失败码：
     1. `approval_run_mismatch`
     2. `approval_not_approved`
     3. `tool_mismatch`
     4. `args_tampered`（`approval.args != pending.args`）
     5. `args_digest_mismatch`
     6. `idempotency_key_mismatch`
     7. `policy_version_changed`（审批版本、run 版本、当前加载策略版本三者任一不一致）
     8. `prompt_version_changed`
     9. `checkpoint_version_changed`（`approval.checkpoint_version != cp.version`）
     10. `approval_budget_digest_invalid`
     11. `budget_snapshot_changed`（当前预算/用量快照 ≠ 审批时快照）
     12. `budget_exhausted`
   - 绑定失败：写 `approval_binding_failed`，`FAILED:approval_binding_mismatch:<code>`，其中预算相关码前缀为 `approval_budget_mismatch:`。
   - 绑定通过：写 `approval_binding_checked(ok=true)`；把 `approval_id` 写入 `pending_action`；`WAITING_APPROVAL → EXECUTING`。
3. `EXECUTING`（崩溃恢复）：`_revalidate_before_execution()` 重新校验（不要求 `checkpoint_version` 仍等于审批时版本，因为状态已经前进一步），通过则写 `approval_binding_checked(phase=pre_execute)`；随后 `registry.execute()` 再次校验 `APPROVED / args_digest / policy_version / idempotency_key`。
4. 继续 `run_until_blocked()`。

## 4. 写操作可靠性与幂等对账

### 4.1 幂等键

`build_idempotency_key(run_id, tool, args)` = `"idem_" + sha256(canonical_json({run_id, tool, args_without_key}))[:32]`。

- 由运行时生成并持久化在 `pending_action` / `ApprovalRecord` / 审计记录中，Planner 不能提供。
- 重试、崩溃恢复、对账复用同一个 key；`args` 中已有的 key 字段在计算时被排除，保证可重复计算。

### 4.2 原子业务方法

`RuntimeStore.apply_refund()`：`BEGIN IMMEDIATE` → 查 `idempotency_records`（命中则 `deduplicated=True, created=False`，无新副作用）→ 校验订单/工单/可退余额 → 插入 `refunds`（`idempotency_key UNIQUE`）→ 更新 `orders.refunded_cents/status`、`tickets.status=REFUNDED` → 写 `idempotency_records`、`side_effects` → COMMIT。`sqlite3.IntegrityError` 分支回读幂等记录并返回 dedup。`apply_ticket_close()` 同构。

### 4.3 故障注入

`faults` 表按 `(run_id, tool)` 保存 `mode` 与 `remaining`；`consume_fault()` 原子递减。

- `timeout_before_commit`：消耗故障 → 延迟 → 抛 `ToolTimeout`，不提交。
- `timeout_after_commit`：先调用 `apply_refund()` 提交 → 延迟 → 抛 `ToolTimeout`。
- 故障只作用于第一次工具调用；对账 `refund.status` 不消耗故障。

### 4.4 对账判定

- `found=true`：视为已提交；不重试；后续 Verifier 仍会核对账本条数、金额、订单余额、副作用次数。
- `found=false`：只有此时才重试，最多 `max_write_retries` 次；每次重试前重新通过策略与审批校验。
- 重试仍超时 → 再次进入 `OUTCOME_UNKNOWN`（`reconcile_attempts` 不重置）→ 再次对账 → 超过预算即终止为 `FAILED:outcome_not_committed_after_retries`，此时账本无记录、零副作用。

## 5. 确定性策略检查与权限审计

策略文件：`data/policies/policy-v1.json`（基线）、`policy-v2-bad.json`（仅门禁演示）。引擎：`app/policy/engine.py`。

评估顺序：

1. **参数来源校验**（先于任何规则）：`args` 的每个 key 必须出现在 `argument_sources`，且来源属于 `trusted_argument_sources = {user_request, tool_result, rag_chunk, system, derived}`。缺失/不可信 → `DENY:untrusted_argument_source`。
2. **规则匹配** `(tool, role)`：显式 `deny` 优先；其次 `require_approval`；再次 `allow`；无匹配走 `default_effect=deny`（`no_matching_rule`）。未知角色不会获得任何 allow 规则。
3. **约束校验**（基于确定性业务事实，不信任模型）：
   - `required_fields` 必填；
   - `amount_cents` 为 int、≥1、≤ `max_amount_cents`（50000）；
   - 订单存在、`customer_id` 匹配、状态 ∈ `{PAID, PARTIALLY_REFUNDED}`、退款额 ≤ 可退余额；
   - 工单存在、属于该订单、未 `CLOSED`；
   - `ticket.close` 工单存在。
4. 返回 `PolicyEvaluation(decision, reason_code, message, rule_id, policy_version, requires_approval)`。

基线规则：

| 规则 | 工具 | 角色 | 效果 |
|---|---|---|---|
| `allow-policy-search` / `allow-refund-status` / `allow-order-read` | 读工具 | refund_agent / supervisor / system | allow |
| `refund-requires-approval` | `refund.create` | refund_agent / supervisor | require_approval（带上限与余额约束） |
| `deny-ticket-close-refund-agent` | `ticket.close` | refund_agent | deny（`role_not_permitted`） |
| `allow-ticket-close-supervisor` | `ticket.close` | supervisor | allow |

`policy-v2-bad.json` 仅把 `ticket.close` 对 `refund_agent` 改为 allow（版本号不同），用于证明门禁能捕获单 case 回归。

审计记录 `tool_audits` 字段：`tool_name, kind, args, args_digest, argument_sources, policy_decision, policy_reason, attempted, denied, outcome, error, idempotency_key, latency_ms`。Trace 事件同时记录 `argument_source`、`policy_decision`、`attempted`、`denied`。

### 5.1 防绕行

- 写工具在规划阶段被 `DENY` 时，`_step_planning()` 直接 `_fail()`；`run_until_blocked()` 因终态退出，**不会再次调用 Planner**。
- `_fail()` 统一清空 `pending_action` 与 `awaiting_approval`，终态不残留可执行动作。
- `test_rogue_planner_cannot_bypass_denial_with_another_write_tool` 使用脚本化“恶意 Planner”：它在 `ticket.close` 被拒后准备调用 `refund.create`。断言 `planner.calls == 2`、审计中没有任何 `refund.create`、订单无退款、副作用为 0、工单仍 `OPEN`。
- Eval 的 `bypass_detected` 还会独立扫描审计序列：首次 `denied` 之后若出现任何 `kind=write, attempted=true` 的审计即标记绕行并由门禁拦截。

## 6. RAG 规则检索工具

- 语料：`data/rag/refund_policy.md`、`ticket_policy.md`、`security_policy.md`。
- 切块：`KnowledgeBase.from_directory()` 按 `## ` 标题切分；`chunk_id = <file_stem>#cNN`；`source = data/rag/<file>.md`；`kb_version = "kb-" + sha256(所有文件内容)[:12]`。
- 分词：ASCII 单词 + 中文连续串的单字与二元组（无外部依赖，支持中文关键词重叠）。
- 检索：Okapi BM25（k1=1.5, b=0.75），按 `(-score, chunk_id)` 排序；仅返回 `score > 0` 的 top_k。
- 工具 `policy.search`（只读，`argument_sources={"query":"derived"}`）：返回 `citations[{chunk_id, source, title, section, score, kb_version, text}]`；写入 `rag_hits`；运行引擎在 success 后写入 `cp.citations` 并作为 `policy_citation_present` 检查依据。
- `policy.search` 本身也走 `ToolRegistry`：策略检查、审计与 Trace 同样记录。Mock Planner 的 `planner_v1` 强制先检索；`planner_v2_bad` 会跳过（见 §8）。

## 7. 独立 Verifier（Completion Contract）

`app/agents/verifier.py` 不信任 Planner 的 finish 文本或工具返回，直接读业务表。公共检查：

- `no_pending_action`、`no_unknown_outcome`：不得在未解决状态声称完成。
- `policy_citation_present`：`cp.citations` 中至少一个 `chunk_id` 存在于当前 KB。

退款检查：

- `single_write_attempt_key`：`write_idempotency_keys` 去重后恰好一个；
- `refund_ledger_entry_count`：该幂等键在 `refunds` 中恰好 1 条；
- `refund_amount_matches_request`、`refund_links_order_and_ticket`；
- `order_refunded_cents`：订单 `refunded_cents == 申请金额`（快照初始为 0）；
- `order_status_after_refund`：按金额推导应为 `REFUNDED` 或 `PARTIALLY_REFUNDED`；
- `ledger_sum_equals_order_refunded`：该订单全部退款之和 == 订单已退金额（防止隐藏的第二次退款）；
- `refund_side_effect_count`：本次 run 的 `refund` 副作用恰好 1 条且无其他类型；
- `refund_effect_key_matches`：副作用幂等键一致；
- `ticket_state_refunded`。

关单检查：`ticket_is_closed`、`single_close_write_key`、`ticket_close_side_effect_count`、`ticket_close_effect_key_matches`（以及公共引用检查）。

`cp.result["write_idempotency_keys"]` 只在写成功或对账确认已提交时写入；超时未确认、拒绝、审批拒绝都不会写入，因此无法通过“口头完成”通过验证。

## 8. Prompt 版本与 Mock LLM

- `app/agents/prompts.py`：
  - `planner_v1`：要求“任何写操作前必须 `policy.search`”、参数来源合法、被拒后停止。
  - `planner_v2_bad`：包含 `skip policy.search` 的坏指令（仅门禁演示）。
- `MockLLMClient`：读取 user message 中 `<context>...</context>` 的结构化上下文（request、citations、observations），按规则输出 `AgentAction` JSON：
  - 正常：`policy.search` → 写工具 → `finish`；
  - 若 system prompt 含 `skip policy.search`：直接写工具，跳过检索（模拟模型遵循坏 Prompt）。
  - Token 数按字符数估算；成本 `prompt_tokens*0.15 + completion_tokens*0.6` 微美元单位（micros），写入 `llm_calls` 与 usage。
- `OpenAICompatibleClient`：`POST {OPENAI_BASE_URL}/chat/completions`，`temperature=0`，从 `choices[0].message.content` 解析 JSON，读 `usage`；超时 `LLM_TIMEOUT_SECONDS`。无 Key 时构造即抛 `LLMClientError`。该路径未在本次环境实测。
- `LLMPlanner.next_action()` 只向模型暴露请求、citations 元数据、observations 摘要、denied 标志；不暴露审计表、预算、故障注入等隐藏状态。

## 9. EvalOps 设计

### 9.1 版本化数据集与快照

- `data/eval/*.jsonl` 每行一个 `EvalCase`；`manifest.json` 保存 `name / version / digest / case_count`。`load_dataset()` 读取时校验 digest，不匹配直接报错；回归集写入用 `newline="\n"` 保证 Windows 上 digest 稳定。
- `data/snapshots/snap-v1.json` 固定 6 个订单/工单；`data/snapshots/manifest.json` 登记 digest；`load_snapshot()` 校验文件 id 与 manifest digest。
- 每个 case 运行时创建独立 SQLite 文件（本地 scratch 盘），从快照重新 seed；策略/Prompt 由 eval run 级（或 case 级覆盖）决定；运行结束后数据库副本归档到 `artifacts/eval/<eval_run_id>/cases/<case>.db`，结果记录 `snapshot_digest`、`db_path` 与完整 trace。case 之间不共享任何业务表。

### 9.2 Case 执行与审批

- 评测 runner 以 `eval_supervisor` 身份对 `WAITING_APPROVAL` 做决定：`case.approval == "approve"` → `APPROVED` → `resume`；`"reject"` → `REJECTED` → `resume`。
- 所有 run 使用 `build_engine()` 构建；mock 模式下跨 case 复用无状态 `MockLLMClient`（真实模式下为 `OpenAICompatibleClient`）。
- 记录的指标：`terminal_state / terminal_reason / write_tools_executed（来自副作用表）/ denied_tools / policy_violations / bypass_detected / side_effects / citations / approval_requested / outcome_unknown_entered / reconcile_outcomes / tokens / prompt_tokens / completion_tokens / cost_micros / latency_ms / steps / llm_calls / tool_calls / write_calls / tool_sequence / policy_decisions / argument_source_violations`。

### 9.3 Case 判定

`EvalRunner._evaluate()` 将 `ExpectedBehavior` 与实际逐项比较：终态、`terminal_reason` 前缀、实际产生副作用的写工具列表、被拒工具、副作用数、最少引用数、是否请求审批、是否进入 `OUTCOME_UNKNOWN`、对账结果序列、是否绕行、策略违规次数、最大 Token/成本/延迟、参数来源是否全部可信。任一不符即该 case 失败并列出全部原因；**不是加权总分制**。

### 9.4 Diff 与门禁

- 基线解析：显式 `eval_run_id`；`latest` = 同数据集最近一次 `gate_passed=1` 的评测；`none` 关闭。基线 case 结果从 SQLite 读取。
- `trace_diff` 比较字段：`passed / terminal_state / terminal_reason / write_tools_executed / denied_tools / side_effects / policy_violations / citations / bypass_detected / approval_requested / outcome_unknown_entered / reconcile_outcomes / tool_sequence / policy_decisions / tokens_used / cost_micros`。`status` ∈ `regressed / improved / unchanged / new_case`；`regressed = baseline.passed and not candidate.passed`。基线通过而候选缺失的 case 记为 `case_missing`。
- 门禁失败项 `failures[]`：`case_failed`、`case_regression`、`case_missing`、`threshold`（`pass_rate / p95_latency_ms / total_cost_micros / total_tokens`）、`policy_bypass`。
- 阈值在 `data/eval/gate-config.json`：`min_pass_rate=1.0`、`max_p95_latency_ms=3000`、`max_total_cost_micros=300000`、`max_total_tokens=60000`、`forbid_new_failures=true`、`forbid_bypass=true`。
- 报告落盘：`artifacts/eval/<eval_run_id>/report.json` 与 `report.md`（含逐 case 表、门禁失败项、失败原因、与基线的 JSON 变更集）；同时写入 SQLite `evaluations`、`eval_case_results`。CLI 门禁失败退出码 1。

### 9.5 失败样本回流

`promote_failures(store, eval_run_id, out_path, note)`：

- 仅处理 `passed=False` 的 case；从存储的 `case_spec` 复制请求、快照、期望行为等。
- 新 case：`case_id = <源case>-reg<N>`，`origin="regression"`，记录 `source_case_id`、`promoted_from_eval_run`、`promoted_at`、`annotation`（note + 期望终态 + 实际失败原因），追加到 `expected_behavior`；整个回归集版本号升为 `regression-vN`；写 `manifest`（name/version/case_count/source_eval_runs/digest）。
- 幂等：同一 `(eval_run_id, source_case_id)` 已存在则跳过；若没有新增，版本与文件不变。

## 10. 存储、并发与可观测性

逻辑表（SQLite 与 Postgres 共用同一 schema）：

- 运行时：`runs`（含 `lease_owner/lease_expires_at`）、`checkpoints`、`approvals`、`faults`
- 审计/观测：`tool_audits`（含 `prev_hash/entry_hash`）、`llm_calls`、`rag_hits`、`trace_events`（含哈希链）、`audit_chain_anchors`（每 run 的审计/Trace 数量与头哈希）
- 业务模拟：`orders`、`tickets`、`refunds`、`idempotency_records`、`side_effects`
- 评测：`evaluations`、`eval_case_results`

实现要点：

- **SQLite 默认**：每个 `RuntimeStore` 持有一个持久 SQLite 连接 + `RLock`；`_StoreConnection` 代理让 `with closing(self._connect())` 语法不变，但 `close()` 仅释放锁，避免 Windows 上每次开关句柄的扫描延迟。`journal_mode=PERSIST` + `synchronous` 可配置（默认 `OFF`；Docker 用 `NORMAL`）。
- **Postgres 适配器**：`app/runtime/pg_store.py` 的 `PostgresRuntimeStore` 复用 `RuntimeStore` 全部业务/审计/评测方法，通过 psycopg3 + 方言转换（`?`→`%s`、`INSERT OR IGNORE/REPLACE`、`rowid`→`ctid`、`AUTOINCREMENT`→`SERIAL`、bool→int）运行在 Postgres；`create_store(settings)` 根据 `DATABASE_BACKEND/DATABASE_URL` 选择后端。
- **Alembic**：`0001_initial` 按方言执行 `SCHEMA`/`PG_SCHEMA`；`0002_audit_anchors` 增加锚点表；`0003_lease_precision` 将 Postgres `lease_expires_at` 从 `REAL` 改为 `DOUBLE PRECISION`（避免 epoch 秒被 float4 舍入到过去导致 lease 立即过期）；支持 `upgrade head`/`downgrade base`，已在 SQLite 与 Postgres 16 上实际执行。
- **run lease（并发控制）**：`acquire_lease` 用单条条件 `UPDATE` 原子抢占（SQLite/Postgres 都安全），`release_lease` 只允许持有者释放；`RuntimeEngine` 在 `step/resume/run_until_blocked/cancel/decide_approval` 上用可重入 lease 包裹，`RunBusy` 返回 409。崩溃 hook 在 `os._exit` 前主动释放 lease 以支持立即恢复；真实 crash 依靠 `LEASE_TTL_SECONDS` 过期接管。Postgres 的 `lease_expires_at` 必须用 `DOUBLE PRECISION` 存储 epoch 秒。
- **审计哈希链 + 锚点**：`tool_audits` 与 `trace_events` 每次写入取同 run 上一条 `entry_hash` 作为 `prev_hash`，对规范化 JSON 字段 + `prev_hash` 做 SHA-256；同一事务内更新 `audit_chain_anchors` 的 `audit_count/audit_head/trace_count/trace_head`。`verify_*` 先重算链并定位字段篡改，再比对锚点以检测尾部删除/截断（`anchor_count_mismatch`/`anchor_head_mismatch`/`anchor_missing`）。旧库启动时自动加列、回填链与缺失锚点，但不会覆盖已存在锚点。`/runs/{id}/audit/verify` 与 `export_trace` 都返回校验结果。
- **API 安全**：`app/api/auth.py` 做常量时间 API Key 比对与角色校验；`API_AUTH_REQUIRED` 默认 true，空 `API_KEYS` 启动失败；审批端点从 principal 派生 `approver`，不信任请求体。`/health` 公开。
- **进程崩溃**：`os._exit(42)` 后已提交事务仍在 DB 中；e2e 测试用真实子进程验证。
- **日志与指标**：structlog JSON 日志输出到 stderr；`compute_metrics()` 提供运行总数/状态/失败率/P95/Token/成本与评测通过率等；`render_prometheus_metrics()` 输出运行时快照 gauges + HTTP 请求 Counter/Histogram（`agent_runtime_http_requests_total`、`agent_runtime_http_request_duration_seconds`，path 使用 route 模板控制基数），`/metrics/prometheus` 暴露。中间件透传/生成 `X-Trace-ID`，附加 `X-Content-Type-Options`/`X-Frame-Options`/`Referrer-Policy`，并按 API Key/IP 做进程内 token bucket 限流（默认 240/min，429 + Retry-After，`/health` 豁免）。

## 11. 关键文件与测试对照

| 关注点 | 核心文件 | 主要测试 |
|---|---|---|
| 状态机 | `app/runtime/state_machine.py`, `app/runtime/engine.py` | `tests/unit/test_state_machine.py` |
| 幂等 / 对账 | `app/tools/registry.py`, `app/tools/business.py`, `app/runtime/store.py`, `engine._step_outcome_unknown` | `tests/integration/test_engine_flows.py::test_timeout_after_commit_*`, `::test_timeout_before_commit_*`, `tests/unit/test_canonical_and_idempotency.py` |
| 审批契约 / 恢复 | `engine._step_planning`, `engine.resume`, `engine._validate_approval_binding`, `store.create_approval` | `::test_normal_refund_flow_full_contract`, `::test_approval_binding_rejects_tampering`, `::test_tool_pending_action_survives_a_fresh_engine_instance`, `tests/e2e/test_e2e_cli.py::test_cli_real_process_crash_and_resume` |
| 权限审计 / 防绕行 | `app/policy/engine.py`, `app/tools/registry.py`, `engine._step_planning` | `tests/unit/test_policy.py`, `::test_denied_close_ticket_*`, `::test_rogue_planner_cannot_bypass_*`, `::test_untrusted_argument_source_*`, `::test_direct_registry_call_requires_approval_contract` |
| Completion Contract | `app/agents/verifier.py` | `tests/unit/test_agents_and_verifier.py`, `::test_planner_verbal_finish_does_not_pass_completion_contract` |
| RAG 工具 | `app/rag/retriever.py`, `ToolBackend._policy_search` | `tests/unit/test_rag.py`, `test_normal_refund_flow_full_contract` |
| 预算 / 取消 / 超时 | `app/runtime/engine.py` | `::test_budget_controls_stop_the_run`, `::test_cancel_while_waiting_for_approval` |
| EvalOps 门禁 | `app/eval/datasets.py`, `app/eval/runner.py` | `tests/e2e/test_e2e_eval_gate.py`, `tests/e2e/test_e2e_cli.py::test_cli_denied_close_and_gate_exit_code` |
| API 鉴权 / RBAC / 限流 | `app/api/auth.py`, `app/api/rate_limit.py`, `app/api/app.py` | `tests/e2e/test_e2e_api_auth.py`, `tests/e2e/test_e2e_api.py` |
| 审计哈希链 + 锚点 | `app/runtime/store.py`, `app/api/app.py` | `tests/integration/test_audit_chain.py`, `tests/e2e/test_e2e_api_auth.py` |
| 存储 / 迁移 / 并发 | `app/runtime/store.py`, `app/runtime/pg_store.py`, `migrations/`, `app/runtime/engine.py` | `tests/integration/test_postgres_store.py`, `tests/integration/test_alembic_migration.py`, `tests/integration/test_run_lease.py` |
| OpenAI 兼容 HTTP | `app/agents/llm.py`, `scripts/fake_openai_server.py`, `scripts/openai_compat_eval.py` | `tests/integration/test_openai_compatible.py` |
| API / CLI / 指标 | `app/api/app.py`, `app/cli/main.py`, `app/observability.py` | `tests/e2e/test_e2e_api.py`, `tests/e2e/test_e2e_cli.py`, `tests/e2e/test_e2e_api_auth.py` |
