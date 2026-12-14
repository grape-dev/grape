# Issue #6758 — 任务拆解（task）

## T1 预算解析与上下界

- [ ] `probe_dispatch` 新增 `_PROBE_TIMEOUT/_PROBE_TIMEOUT_MIN/_PROBE_TIMEOUT_MAX`
- [ ] 新增 `probe_timeout_budget(engine_name)`：env > descriptor `probe.timeout` > 缺省 30s，clamp `[5,600]`，非法值回退告警
- [ ] descriptor `_validate` 校验可选 `probe.timeout` 为正数
- [ ] `codex.json` 声明 `probe.timeout: 180`

## T2 cli_run 使用预算并报告

- [ ] cli_run 分支改用 `probe_timeout_budget`，实际超时 `min(budget, remaining)`
- [ ] 结果携带 `budget` 与实际耗时 `latency`
- [ ] 超时错误文本 `timeout (budget=Xs, elapsed=Ys): model response exceeded budget`

## T3 失败原因分类

- [ ] 新增 `_classify_probe_failure`：启动/鉴权/网络/兜底
- [ ] 各失败分支附加 `reason`（`startup`/`auth`/`network`/`model_timeout`/`budget_exhausted`/`cli_error`）

## T4 测试

- [ ] `tests/runtime/test_issue_6758_probe_budget.py`
  - 缺省预算：codex=180，其他=30
  - env 覆盖与 clamp 边界（5/600、越界、非法、非有限）
  - 超时结果含 budget/elapsed/reason=model_timeout
  - 115.9s 误判场景：codex 预算 180 时可用模型返回 ok
  - 失败分类：auth/network/startup 文本
- [ ] 回归：`tests/runtime/test_probe_dispatch.py`、`tests/insight/test_engine_probe_codex.py`

## T5 自审查与交付

- [ ] 5 轴自审查 + 开源前置增量检查（黑名单 + 敏感扫描，仅 `origin/dev-zj...HEAD`）
- [ ] commit（英文）+ push `feat/issue-6758` + PR（base `dev-zj`）
- [ ] Issue 评论告知 + A2A 通知 QA