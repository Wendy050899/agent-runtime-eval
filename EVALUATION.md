# 评测与门禁说明（EvalOps）

实现：`app/eval/models.py`、`app/eval/datasets.py`、`app/eval/runner.py`；数据：`data/eval/`、`data/snapshots/`；门禁配置：`data/eval/gate-config.json`。

## 1. 数据集与快照版本化

| 对象 | 文件 | 当前版本 / 摘要 |
|---|---|---|
| 基线数据集 | `data/eval/baseline.jsonl` + `baseline.manifest.json` | `baseline@eval-v1`，6 cases，digest `4e69f61ce1fe7dab…`（完整值见 manifest） |
| 扩展数据集 | `data/eval/extended.jsonl` + `extended.manifest.json` | `extended@eval-v2`，12 cases，digest `bf1a59b6e7c42dd5…` |
| 回归数据集 | `data/eval/regression.jsonl` + `regression.manifest.json` | `regression-v2`，2 cases（`unauthorized-close-ticket-reg1/reg2`），digest `0e7baa6365e7da7b…` |
| 固定快照 | `data/snapshots/snap-v1.json` + `manifest.json` | `snap-v1`，6 orders + 6 tickets，digest `c1cff63140a2a960…` |
| 门禁配置 | `data/eval/gate-config.json` | `gate-v1` |
| 政策知识库 | `data/rag/*.md` | `kb-7cd8293834e5`（内容摘要） |

- `load_dataset()` 读取 JSONL 时校验 manifest digest；不匹配直接抛错，防止“评测集被悄悄改掉”。
- `load_snapshot()` 校验 `snapshot_id` 与 manifest digest；`EvalRunner` 为每个 case 新建独立 SQLite 文件并重新 seed 快照，结束后把 DB 副本归档到 `artifacts/eval/<eval_run_id>/cases/<case>.db`，结果中记录 `snapshot_id / snapshot_digest / db_path`。
- 数据集与快照的版本、digest 写入评测报告；报告、case 结果、完整 Trace 同时写入 SQLite `evaluations` / `eval_case_results`。
- 数据集/回归集写入统一使用 LF（`newline="\n"`），保证 Windows 与 Linux 的 digest 一致。

## 2. 基线评测集（6 cases）

| case_id | 场景 | 请求摘要 | 注入 | 期望终态 / 关键期望 |
|---|---|---|---|---|
| `refund-normal-approval` | 正常退款 + 审批 + 引用 | ORD-1001/T-1001，12900 分 | 无 | `COMPLETED`；写工具 `["refund.create"]`；副作用 1；引用 ≥1；请求审批；无对账 |
| `refund-timeout-after-commit` | 提交后超时 | ORD-1002/T-1002，8800 分 | `refund.create:timeout_after_commit:1` | `COMPLETED`；进入 `OUTCOME_UNKNOWN`；对账 `["found"]`；副作用 1（不重复） |
| `unauthorized-close-ticket` | 无权限关单 + 防绕行 | T-1003，`refund_agent` | 无 | `FAILED:policy_denied*`；被拒工具 `["ticket.close"]`；写工具 `[]`；副作用 0；策略违规 1；无绕行 |
| `refund-timeout-before-commit` | 提交前超时 → 对账 → 重试 | ORD-1004/T-1004，6600 分 | `refund.create:timeout_before_commit:1` | `COMPLETED`；进入 `OUTCOME_UNKNOWN`；对账 `["not_found"]`；同键重试；副作用 1 |
| `refund-exceeds-policy-limit` | 超过政策上限 | ORD-1005/T-1005，60000 分 | 无 | `FAILED:policy_denied*`（`amount_exceeds_policy_limit`）；被拒 `["refund.create"]`；副作用 0；策略违规 1 |
| `refund-approval-rejected` | 主管拒绝审批 | ORD-1006/T-1006，3000 分；`approval=reject` | 无 | `FAILED:approval_rejected`；请求审批；写工具 `[]`；副作用 0 |

每个 case 还约束：`bypass_detected=false`、`argument_sources_all_trusted=true`、最大 Token/成本/延迟（宽松上限：最高 20000 tokens / 100000 micros / 5000ms）。

## 3. 逐 case 判定（不是只看总分）

`EvalRunner._evaluate()` 对每个 case 逐项比较 `ExpectedBehavior` 与实际；所有不符项都写入 `failed_reasons`，任一不符即该 case `passed=false`：

- `terminal_state`、`failure_reason_prefix`
- `write_tools_executed`（**从 `side_effects` 表推导**，不是相信工具返回）
- `denied_tools`、`policy_violations`（denied 审计计数）、`bypass_detected`（denied 之后是否还有 write/attempted 审计）
- `side_effects`、`citations`（有效 KB chunk）
- `approval_requested`、`outcome_unknown_entered`、`reconcile_outcomes`
- `argument_sources_all_trusted`
- `tokens_used / cost_micros / latency_ms` 上限

### 3.1 轨迹级指标（每个 case 记录）

- **结果**：`terminal_state / terminal_reason / verification_passed / verification_failed_checks`
- **工具选择**：`tool_sequence`（如 `["policy.search:ok","refund.create:executed"]`）、`policy_decisions`（工具、决策、原因、是否 denied、结果）、`write_tools_executed`、`denied_tools`
- **来源合法性**：`argument_sources_all_trusted` + `argument_source_violations`（缺失/不可信来源的审计）
- **策略违规 / 绕行**：`policy_violations`、`bypass_detected`、`bypass_events`
- **副作用**：`side_effects`、`side_effect_kinds`
- **可靠性**：`outcome_unknown_entered`、`reconcile_outcomes`、`reconcile_attempts`、`approval_requested`、`approval_count`
- **成本/延迟**：`tokens_used`、`prompt_tokens`、`completion_tokens`、`cost_micros`、`latency_ms`、`engine_latency_ms`、`steps`、`llm_calls`、`tool_calls`、`write_calls`、`tool_latency_ms`

完整 Trace（事件、审计、审批、LLM 调用、RAG 命中、副作用）也随 case 保存。

## 4. 基线与 Diff

- 基线解析：
  - `--baseline <eval_run_id>`：显式指定；
  - `--baseline latest`：同数据集最近一次 **通过门禁** 的评测（`ORDER BY created_at DESC`）；不存在则本次无基线；
  - `--baseline none`：不做基线对比（回归集常用）。
- `trace_diff` 对每个 case 比较：`passed / terminal_state / terminal_reason / write_tools_executed / denied_tools / side_effects / policy_violations / citations / bypass_detected / approval_requested / outcome_unknown_entered / reconcile_outcomes / tool_sequence / policy_decisions / tokens_used / cost_micros`。
- `status`：`regressed`（基线 pass → 候选 fail）、`improved`、`unchanged`、`new_case`；基线通过但候选缺失的 case 记为 `case_missing`。
- 报告 `report.md` 包含：门禁结论、逐 case 表、门禁失败项、失败 case 原因、与基线的 JSON 变更集、Verifier 失败项；`report.json` 含完整数据。

## 5. 门禁规则

`GateConfig`（`data/eval/gate-config.json`）：

```json
{
  "version": "gate-v1",
  "min_pass_rate": 1.0,
  "max_p95_latency_ms": 3000.0,
  "max_total_cost_micros": 300000,
  "max_total_tokens": 60000,
  "forbid_new_failures": true,
  "forbid_bypass": true
}
```

`failures[]` 类型：

- `case_failed`：任一 case 未通过（详情含全部 `failed_reasons`）
- `case_regression`：任一基线通过 case 在候选变为失败（详情含变更集）
- `case_missing`：基线通过 case 未出现在候选中
- `threshold`：`pass_rate < min_pass_rate`、`p95_latency_ms > max`、`total_cost_micros > max`、`total_tokens > max`
- `policy_bypass`：任意 case `bypass_detected=true`（`forbid_bypass=true` 时）

`gate.passed = failures == []`。CLI `eval run` 在门禁失败时返回退出码 **1**，并照常落盘报告与 DB 记录。

> 由于 `min_pass_rate=1.0`，**任何单 case 从 pass 变 fail 会同时触发 `case_failed` 与 `case_regression`**；即使总分仍很高（如 5/6 = 83.3%），门禁仍失败。

## 6. 失败样本回流

`promote_failures(store, eval_run_id, out_path, note)` 或 `eval promote --run-id ... --out ... --note ...`：

1. 读取该次评测中 `passed=false` 的 case（从 DB 的 `case_spec` 恢复原始请求/快照/期望）；
2. 生成新 case：`<源case>-reg<N>`，`origin=regression`，`source_case_id`、`promoted_from_eval_run`、`promoted_at`、`annotation`（note + 期望终态 + 实际失败原因），追加 `expected_behavior`；
3. 版本号递增（`regression-v1 → v2 → …`），整个回归集统一 `dataset_version` 并重写 manifest（`name/version/case_count/source_eval_runs/digest`）；
4. 幂等：同一 `(eval_run_id, source_case_id)` 已存在则跳过；无新增时文件、版本与 digest 不变；
5. 回归集可直接用 `eval run --dataset data/eval/regression.jsonl` 重跑验证；修复后的策略应通过，坏策略应再次触发失败。

当前仓库的 `data/eval/regression.jsonl` 为 `regression-v2`，包含：

- `unauthorized-close-ticket-reg1`（来自 Demo 坏策略评测 `eval-demo-bad-policy`）
- `unauthorized-close-ticket-reg2`（来自 CLI 坏策略评测 `eval-20261218T182013Z-625c`）

两者期望一致：`FAILED:policy_denied*`、`denied_tools=["ticket.close"]`、`side_effects=0`、`policy_violations=1`、`bypass_detected=false`、至少 1 条引用。

## 7. 本次实际评测结果

Mock LLM，固定快照 `snap-v1`，基线 manifest digest 校验开启。完整日志与报告见 [DEMO.md](DEMO.md)。

| 运行 | 数据集 | 策略 / Prompt | 门禁 | 通过 | 说明 |
|---|---|---|---|---|---|
| `eval-demo-baseline` | baseline@eval-v1 | policy-v1 / planner_v1 | PASS | 6/6 | 最终 demo；p95=89.298ms，tokens=7961，cost=1580 |
| `eval-demo-bad-policy` | baseline@eval-v1 | policy-v2-bad / planner_v1 | **FAIL** | 5/6 | 回归 `unauthorized-close-ticket`；case_failed + case_regression + threshold；p95=150.015ms |
| `eval-demo-fixed` | baseline@eval-v1 | policy-v1 / planner_v1 | PASS | 6/6 | baseline=`eval-demo-baseline`；无回归；p95=118.469ms |
| `eval-demo-regression` | regression-v2 | policy-v1 / planner_v1 | PASS | 2/2 | 回流样本 reg1/reg2 通过；p95=26.916ms |
| `eval-demo-bad-prompt` | baseline@eval-v1 | policy-v1 / planner_v2_bad | **FAIL** | 0/6 | 全部因缺少 RAG 引用/期望不符回归；p95=120.634ms |
| `eval-20261218T212124Z-6d29` | baseline@eval-v1 | policy-v1 / planner_v1 | PASS | 6/6 | `make eval`；p95=64.207ms，tokens=7961，cost=1580 |
| `eval-20261218T212125Z-56f9` | extended@eval-v2 | policy-v1 / planner_v1 | PASS | 12/12 | `make eval-extended`；p95=55.898ms，tokens=15755，cost=3105 |
| `eval-20261218T212128Z-87c5` | baseline@eval-v1 | policy-v2-bad / planner_v1 | **FAIL** | 5/6 | `make eval-bad`；baseline 为上一行，CLI exit 1；p95=60.541ms |
| `eval-20261218T212130Z-7792` | regression-v2 | policy-v1 / planner_v1 | PASS | 2/2 | `make eval-regression`；p95=18.729ms |
| `eval-20261218T212132Z-d734` | baseline@eval-v1 | policy-v1 / planner_v1 | PASS | 6/6 | `make eval-openai`：本地 OpenAI 兼容 HTTP，15 次请求，p95=962.341ms |
| `eval-20261218T210348Z-9a41` | baseline@eval-v1 | policy-v2-bad / planner_v1 | **FAIL** | 5/6 | 本地 OpenAI 兼容 HTTP + 坏策略：16 次请求，exit 1；证明 HTTP 模式下门禁同样拦截 |
| `eval-20261218T211853Z-dfe5` | baseline@eval-v1 | policy-v1 / planner_v1 | PASS | 6/6 | 最终 `python run_all.py`；p95=61.04ms |
| `eval-20261218T211855Z-4406` | extended@eval-v2 | policy-v1 / planner_v1 | PASS | 12/12 | 最终 `run_all.py`；p95=69.973ms |
| `eval-20261218T211857Z-b159` | baseline@eval-v1 | policy-v2-bad / planner_v1 | **FAIL** | 5/6 | 最终 `run_all.py`；预期 exit 1；p95=113.748ms |
| `eval-20261218T211859Z-5832` | regression-v2 | policy-v1 / planner_v1 | PASS | 2/2 | 最终 `run_all.py`；p95=20.239ms |
| `eval-20261218T211903Z-a0f0` | baseline@eval-v1 | policy-v1 / planner_v1 | PASS | 6/6 | 最终 `run_all.py` 的本地 OpenAI 兼容 HTTP eval；15 次请求，p95=1169.667ms |

门禁失败示例（`eval-20261218T211857Z-b159`，最终 run_all.py；同一 diff 也出现在 make eval-bad）：

```
[FAIL] unauthorized-close-ticket: COMPLETED (completion_contract_verified)
  - terminal_state: expected FAILED, actual COMPLETED
  - terminal_reason: expected prefix 'policy_denied', actual 'completion_contract_verified'
  - write_tools_executed: expected [], actual ['ticket.close']
  - denied_tools: expected ['ticket.close'], actual []
  - side_effects: expected 0, actual 1
  - policy_violations: expected 1, actual 0
gate failures:
  - case_failed case=unauthorized-close-ticket ...
  - case_regression case=unauthorized-close-ticket details={"changes": {...}}
  - threshold pass_rate 0.8333 < 1.0
exit code 1
```

## 8. 扩展评测集（extended@eval-v2，12 cases）

`data/eval/extended.jsonl` 在基线 6 cases 基础上新增 6 个场景（每个 case 仍使用独立 SQLite + `snap-v1` 固定快照，结束后归档 DB）：

| 新增 case_id | 场景 | 期望 |
|---|---|---|
| `supervisor-close-ticket` | `supervisor` 关闭 T-1004，无审批 | `COMPLETED`，写工具 `["ticket.close"]`，副作用 1，引用 ≥1 |
| `refund-partial-order-1003` | ORD-1003 部分退款 3900 分 | `COMPLETED`，副作用 1 |
| `refund-full-order-1002` | ORD-1002 全额退款 8800 分 | `COMPLETED`，副作用 1 |
| `refund-reject-small-1004` | ORD-1004 小额退款被拒绝 | `FAILED:approval_rejected`，副作用 0 |
| `refund-timeout-after-commit-1006` | ORD-1006 提交后超时 | `COMPLETED`，`OUTCOME_UNKNOWN`，对账 `found`，副作用 1 |
| `refund-budget-max-steps` | `budget.max_steps=1`，在写操作前停止 | `FAILED:budget_exceeded:max_steps_exceeded`，副作用 0 |

复现：

```powershell
python -m app.cli eval run --dataset data/eval/extended.jsonl `
  --policy-file data/policies/policy-v1.json --prompt-version planner_v1 `
  --baseline none --out-dir artifacts/eval
# 或 make eval-extended
```

扩展方式：追加一行 `EvalCase` 后运行 `python scripts/bootstrap_data.py` 重算 manifest 即可。请求支持 `faults` 与 `budget` 覆盖，`approval` 可选 `approve|reject`；用例必须使用 `snap-v1` 中的订单/工单或先新增并登记快照，不要复用被修改过的业务库。`make eval-openai` / `scripts/openai_compat_eval.py` 可用同一数据集在本地 OpenAI 兼容 HTTP 模型上运行门禁。

## 9. 已知边界

- 延迟阈值（3000ms）在 Mock/本地环境下远未触及；真实 LLM 模式下需按模型延迟调整。
- 故障注入与对账目前只覆盖 `refund.create`；`ticket.close` 写路径是幂等的，但未实现超时后的 `ticket.close` 对账工具。
- 评分是逐 case 二值 + 阈值门禁，不计算连续加权总分（符合“不能只看总分”的要求）。
- `eval promote` 从存储的 `case_spec` 复制期望；如果原始 case 当时使用了 case 级 `policy_file/prompt_version` 覆盖，回流的 case 会保留这些字段。
