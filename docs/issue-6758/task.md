# Issue #6758 — 任务拆解（task）

## T1 预算解析与上下界

- [x] `probe_dispatch` 新增 `_PROBE_TIMEOUT/_PROBE_TIMEOUT_MIN/_PROBE_TIMEOUT_MAX`（五源登记见常量注释）
- [x] 新增 `probe_timeout_budget(engine_name, descriptor=None)`：env > descriptor `probe.timeout` > 缺省 30s，clamp `[5,600]`，非法值回退告警
- [x] descriptor `_validate` 校验可选 `probe.timeout` 为正的有限数（`inf` 被挡下）
- [x] `codex.json` 声明 `probe.timeout: 180`

## T2 cli_run 使用预算并报告

- [x] cli_run 分支改用 `probe_timeout_budget`，实际超时 `min(budget, remaining)`
- [x] 结果携带 `budget`（实际生效超时）与 `configured_budget`（配置预算）与实际耗时 `latency`
- [x] 超时错误文本 `timeout (budget=Xs, elapsed=Ys): model response exceeded budget`

## T3 失败原因分类

- [x] 新增 `_classify_probe_failure(error, returncode=None)`：退出码/errno 结构化判据优先，文本兜底
- [x] 各失败分支附加 `reason`（`startup`/`auth`/`network`/`model_timeout`/`budget_exhausted`/`acp_error`/`cli_error`），含预检、钩子未注册、ACP 回传失败与 worker 预算耗尽出口
- [x] 鉴权按退出码 401/403 或带边界正则；CLI 自报 `timed out` 归 `model_timeout`；`OSError` 按 errno 归 `startup`

## T4 测试

- [x] `tests/runtime/test_issue_6758_probe_budget.py`
  - 缺省预算：codex=180，其他=30
  - env 覆盖与 clamp 边界（5/600、越界、非法、非有限）
  - 超时结果含 budget/configured_budget/elapsed/reason=model_timeout
  - 115.9s 误判场景：codex 预算 180 时可用模型返回 ok
  - 失败分类：auth/network/startup 文本 + 401 退出码 + 裸数字边界 + 自报超时 + errno
  - 预算耗尽出口（cli_run/ACP/worker）：`status=fail`、`budget=0.0`、`configured_budget`、`reason=budget_exhausted`
  - 预检/钩子未注册/ACP 回传失败出口的 `reason` 非空（`cli_error` / `acp_error`）
  - 心跳落库：上报 `reason` 后可从 `agent_runtimes.probe_reason` 读回（含 `budget_exhausted`）
- [x] 回归：`tests/runtime/test_probe_dispatch.py`、`tests/insight/test_engine_probe_codex.py`、`test_engine_descriptor*`、`test_issue_5371_probe_budget`、`test_local_probe_acp_gate`、`tests/insight/test_issue_4228_runtime_online_convergence`、`test_issue_490_probe_idempotent`

## T5 失败原因落库与看板

- [x] 注册式迁移 `202612140002` 补 `agent_runtimes.probe_reason`（kind=safe + post_check）
- [x] 心跳消费五个 UPDATE 分支写入 `probe_reason`
- [x] `dashboard_runtime_rows` 补选该列，`insight/routes/dashboard.py` 下发 `probe_reason`

## T6 CI 注册

- [x] `.github/workflows/lint.yml` 新增 `test_issue_6758_probe_budget.py` 入口（逐文件清单制无目录兜底）

## T7 自审查与交付

- [x] 5 轴自审查 + 开源前置增量检查（黑名单 + 敏感扫描，仅 `origin/dev-zj...HEAD`）
- [x] 提交（英文）+ push `feat/issue-6758` + PR（base `dev-zj`）
- [x] Issue 评论告知 + A2A 通知 QA