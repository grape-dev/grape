# Plan: Issue #7602

## 根因

`_probe_business_api` 在单一 `deadline`（默认 3.0s）上顺序跑 `health` → `issues`，
两阶段共享同一份剩余预算。公网 TLS/网关往返慢时 `health` 用光全部预算，`issues`
只拿到 `remaining < 0.05` 的防御分支，被记成 `skipped:budget_exhausted`。

后果有三层：
1. 真实归因（403 `denied` / 301→404 `frontend_takeover`）永远读不出——第二次探测
   根本没发生，日志只有 `skipped:budget_exhausted`；
2. `skipped` 与「候选被拒」在 `detail` 里无法区分，调用方只能看到泛化 degraded；
3. skipped 仍是失败，会递增 `fail_streak`，把间歇性慢探测升级成 ERROR，与
   「真实不可达」共用同一升级计数。

## 方案

1. **分阶段预算**（不改总预算 3.0s）：`health` 单阶段封顶
   `min(_HEALTH_STAGE_BUDGET_CAP=1.0, budget/3)`，其余预算（≥ `2/3 budget`，
   恒 ≥ `budget/2`）留给 `issues`。阶段超时同时受总 `deadline` 与自身上限约束，
   `_classify_probe_error` 按**本阶段**超时判 `timeout`（否则 1s 上限下的超时会被
   误判成 `connect_error`）。
2. **budget_exhausted 独立归因**：防御分支记 `error_type=budget_exhausted`、
   `attribution=probe_budget`、`skipped=false`；`_format_probe_stages` 不再输出
   `skipped:<reason>`，改为 `<error_type>/<attribution>`，即 `budget_exhausted/probe_budget`。
   候选级归因按 `denied > frontend_takeover > probe_budget` 取最高优先，
   取代「取第一个非空」的隐式顺序。
3. **fail_streak 语义**：仅当所有阶段都是预算耗尽（没有发生任何真实判定）时
   不递增 `_business_probe_fail_streak`；结果仍为不可确认可达 → 返回 False，
   `_resolve_business_base` 照旧返回 `("", "degraded")`，不注入基址。
4. **指标**：`business_api_probe_metrics` 新增
   `grape_business_api_probe_stage_total{stage,outcome,attribution}` 与
   `grape_business_api_probe_stage_budget_exhausted_total{stage}`；`stage` /
   `outcome` / `attribution` 全部固定枚举，越界折叠为 `other`/`unknown`；
   `install()` 之前 no-op（与既有 collector 同一口径）。
5. **串行项（#3668）**：见下。

## 串行项：PR #3668

核对结论（派发时）：`state=open`、`mergeable=false`、head `6aac98e6`、base
`dev-liufei`。其代码语义（`_StageOutcome` 带 status/attribution、checked 段按
origin 去重、全部候选失败返回 `("", "degraded")`、guard 日志 60s 窗口采样）已由
基线里的 #6700 实现覆盖；基线 `_probe_health` 的签名与 `_probe_business_issues`
的判定口径都比 #3668 版本更完整（多出 `status` 字段）。

#3668 唯一仍缺席的代码增量是 `denied_degraded` fallback reason。本次按 Issue
「合并为一批」口径吸收该项（本单 AC 本身要求阶段归因可区分 `denied`），使
#3668 不再携带独立代码增量、无需并行开第二个同文件 PR。其 `deploy/issue-6672-*.md`
与 `docs/issue-6672/*` 属 sre 落地清单，不属本单范围，不在本 PR 重复。

## seam

- 单测直接打在 `_probe_business_api`（公开行为缝）：`detail["stages"]` 的
  `status`/`attribution`/`error_type` 与 `_format_probe_stages` 的日志串。
- 网络原语复用既有 patch 缝：`_probe_health` / `_probe_business_issues` /
  `_business_probe_timeout`。
- 指标缝：`install(CollectorRegistry())` 后用 `get_sample_value` 读标签值，
  与 #6536 测试同一套写法。

## 不做

- 不改总预算默认值、候选链优先级、strict 模式语义；
- 不做 nginx/边缘 403 放行（#6672 部署清单范围）；
- 不改 60s 日志去重窗口与 checked 段 origin 去重。