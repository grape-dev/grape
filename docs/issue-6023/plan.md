# Issue #6023 方案设计：探测预算 / 短路 / 日志分级 / 失败去重

## 1. 探测预算与顺序

`_probe_business_api(base)` 的默认总预算由 `1.0s` 提升到 `3.0s`
（`_BUSINESS_PROBE_DEFAULT_TIMEOUT`，仍可被 `GRAPE_BUSINESS_API_PROBE_TIMEOUT` 覆盖）。

默认探测链改为：

1. `GET /api/health`：2xx 且为业务健康响应（`server=ok`）→ 立即短路判可达；
2. `GET /api/issues/mine`：401/403 鉴权 JSON → 端点存在，判可达（#3766 保护）；
   301/302/404/405/5xx/HTML → 视为被 admin 前端/网关接管，判不可达。

`/openapi.json`（公网返回 403 HTML）从默认链路移除；`_probe_openapi_family`
函数保留供既有单测与显式诊断使用，不再参与自动探测。

## 2. 失败日志分级与结构化字段

- `_probe_business_api` 记录每个阶段的 `stage / ok / skipped / elapsed_ms / error_type`，
  并按耗时把失败归类为 `timeout`（预算耗尽）或 `unreachable`（快速拒绝/误配），
  写入探测缓存明细（`_probe_detail`）。
- `_resolve_business_base` 全部候选失败时输出聚合日志：
  候选基址（脱敏） + 每候选的阶段明细（含各阶段耗时/错误类型） + `fail_streak=N/M`。
- 日志级别：默认 `WARNING`；`GRAPE_BUSINESS_API_GUARD=strict` 直接抛
  `BusinessApiGuardError` 阻断；同一基址连续 `N`（默认 3，可用
  `GRAPE_BUSINESS_API_PROBE_FAIL_THRESHOLD` 覆盖）次真实失败才升 `ERROR`。

## 3. 缓存与去重

- 探测结果按基址缓存 `60s`（`_BUSINESS_PROBE_DEFAULT_TTL`），缓存明细含阶段耗时。
- 失败日志按 `(runtime_id, 回退基址)` 去重，TTL 同缓存：同一 trace 的多次 prompt
  构建不重复输出同一失败日志。
- 失败计数 `_business_probe_fail_streak` 仅在任何一次真实探测（缓存未命中）失败时累加，
  成功即清零；`_clear_business_probe_cache` 一并清空缓存/计数/去重状态。

## 4. 测试

新增 `tests/kernel/test_issue_6023_business_api_probe_budget.py`：

- 默认预算 ≥3s；慢于旧 1s 的 TLS/网关往返仍判可达（并给出 1s 回归锚点）；
- 默认链路跳过 openapi、health 成功短路 issues；
- 失败默认 WARNING 且含基址/阶段/耗时/错误类型；连续 N 次失败升 ERROR；
- 同一 trace 重复构建只输出一次失败日志；
- `timeout` 与 `unreachable` 分类。

同时更新 #1731 / #3766 既有单测中以旧口径（openapi 兜底、首败即 ERROR）断言的用例。