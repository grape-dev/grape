# Spec: Issue #5068 上游瞬时抖动（模型流异常）导致任务失败

> 目标开发分支：`weekly-mys`

## 目标

上游模型流瞬时抖动（network error / 流中断 / 连接重置 / 网络超时）不应在重试耗尽后
被直接判为 `ProcessKilled` 永久失败；需识别为 `upstream_transient` 可重试错误，按指数
退避自动恢复，并在最终失败时给出「可重新派发 / 需人工介入」的结构化结论。

## 范围

### In Scope
- `network error`、模型流中断、连接重置、网络超时归入 `upstream_transient` 可重试错误。
- 指数退避重试：初始间隔、最大间隔、累计总预算均可配置；退避期间任务保持存活。
- 预算/次数耗尽后写结构化失败原因：`error_class` / `retryable` / `suggested_action`。
- 前端失败卡片对可重试类展示「重新派发」引导；旧事件缺字段降级原文案。
- 抖动重试 / 预算降级测试。

### Out of Scope
- 上游模型服务自身稳定性治理。
- 代码 / 凭据 / 模型不存在等永久错误的重试（保持不重试，直接判死并提示人工介入）。

## 分类口径（与 #4949 对齐）

| error_class | 含义 | retryable | suggested_action |
|-------------|------|-----------|------------------|
| `upstream_transient` | 上游网络抖动 / 模型流中断 / 连接重置 / 网络超时 | true | `redispatch` |
| `empty_output` | exit 0 空输出（模型流静默中断） | true | `redispatch` |
| `auth_config` | 凭据 / 鉴权配置错误 | false | `manual_intervention` |
| `config_error` | 模型不存在 / 模型配置错位 | false | `manual_intervention` |
| `task_failure` | 其余业务失败兜底 | false | `manual_intervention` |

## 退避配置

| 配置项 | 默认 | 语义 |
|--------|------|------|
| `GRAPE_TRANSIENT_RETRY_BASE` | 10s | 初始退避间隔（第 n 次重试等待 base × 2^n） |
| `GRAPE_TRANSIENT_RETRY_MAX_DELAY` | 300s | 单次退避间隔上限 |
| `GRAPE_TRANSIENT_RETRY_BUDGET` | 900s | 累计退避总预算；0 表示不限 |
| `GRAPE_TRANSIENT_RETRY_MAX` | 3 | 最大重试次数；0 = 关闭 |

## 验收标准

- [ ] `network error`（含 `task_start failed after 3 retries (network error)`）归入
  `upstream_transient`，永久错误不命中。
- [ ] 重试使用指数退避，初始间隔 / 最大间隔 / 总预算可配置；退避期间任务仍存活。
- [ ] 预算或次数耗尽后 `failure_info` 含 `retryable` + `suggested_action`，可区分两类。
- [ ] 前端对 `retryable=true` 展示「重新派发」引导；缺字段旧事件保持原文案。
- [ ] 新增抖动重试 / 预算降级测试，既有测试通过。