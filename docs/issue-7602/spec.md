# Spec: Issue #7602 — 业务 API 注入守护分阶段预算与 budget_exhausted 归因

> 基线：`dev-liufei` @ `4bca48e9`。本文是代码侧承接细化。

## 目标

- `health` 阶段不再吃满 3s 共享预算，`issues` 探针恒有可执行预算，慢公网探测下
  仍能拿到真实归因（`denied` / `frontend_takeover`）。
- `budget_exhausted` 从「候选被拒」里分离出来：stages 明细与日志可读、
  不冒充真实失败计入 `fail_streak`、仍不注入基址。
- 阶段归因可统计：reachable / denied / frontend_takeover / timeout /
  connect_error / budget_exhausted 在指标上分别可见。

## 范围

- 改：`src/kernel/prompt_builder.py`（`_probe_business_api` 的阶段预算、
  阶段明细、候选级归因、失败计数、`_format_probe_stages`）。
- 改：`src/kernel/business_api_probe_metrics.py`（阶段归因计数、
  `stage_budget_exhausted` 计数、`denied_degraded` reason）。
- 新增：`tests/kernel/test_issue_7602_business_probe_stages.py`。

## 验收

- `health` 慢（吃满本阶段预算）而 `issues` 可达 → `_probe_business_api` 判可达，
  且 `issues` 拿到的超时 ≥ `budget/2`。
- 预算耗尽路径不再出现 `issues=skipped:budget_exhausted`；`issues` stage 带
  `status` 与 `attribution`，渲染为 `budget_exhausted/probe_budget`。
- 纯 `budget_exhausted` 不递增 `fail_streak`，仍返回 degraded（不注入）。
- 纯 `budget_exhausted` 的守护告警保持 WARNING（不是「首次失败」），文案指向预算
  与探测超时配置，不再断言候选被拒。
- 全部候选 403 拒绝时 `denied_degraded` 计数 +1；混入其它拒绝仍记 `degraded`。
- 指标可区分 reachable / denied / frontend_takeover / timeout / budget_exhausted。
- 既有 kernel 相关用例（#3766 / #6023 / #6536 / #6700 / prompt_builder）全绿。