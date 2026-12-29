# Issue #7542 待决策数值（pending-values）

登记来源：PR #5228 架构守护 B2（Critical）——`src/domains/runtime/engine/env_extra_security.py`
原先写死 `MAX_ENV_REDACT_JSON_DEPTH = 6`，缺少数值五源出处（spec/plan 仅写「超深嵌套按占位收口」）。
按数值五源闸门登记为待决策，不新拍无源数值。

## 当前实现口径

- 嵌套 JSON 字符串的深度上界改为显式环境变量 `GRAPE_ENV_REDACT_JSON_DEPTH`（正整数）配置；
  配置合法时 `depth >= 上限` 收口为 `[REDACTED]`。
- 未配置或非法值（非整数、非正数）时不拍固定深度值，采用 fail-closed 保守语义：
  嵌套 JSON 容器前缀（`depth > 0`）整串占位为 `[REDACTED]`，不把内层值原样回吐。

## 待决策数值

- `GRAPE_ENV_REDACT_JSON_DEPTH` 的默认上限值：
  `<undecided: 需要 env_extra / events 内嵌 JSON 字符串的嵌套深度分布实测（P50 / P95 / P99 / max），
  以及读侧响应体积与结构化可读性评估，用来决定是否设置默认上限及具体取值>`
- 测量范围：现有任务 `env_extra` 快照与 `events.payload` / `agent_logs` / `result` 内所有
  以 JSON 容器前缀起手的字符串；统计每个串再解析进入嵌套 JSON 的层数分布。