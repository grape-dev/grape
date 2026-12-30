# Issue #7542 规格：读侧脱敏递归覆盖嵌套 JSON 字符串

## 目标

`runtime` 读侧的 env 脱敏对任意嵌套层级生效：任何一个任务/事件详情响应都不回显明文凭据。

## 现状

| 位置 | 事实 |
|---|---|
| `src/domains/runtime/engine/env_extra_security.py::_redact_env_value` | 只递归 dict/list；`str` 值原样返回，JSON 字符串内层键不参与匹配 |
| 同文件 `_redact_env_mapping` | 只按顶层键名命中敏感子串 |
| `src/domains/runtime/routes/runtime.py::get_task_detail` | 直接 `redact_env_extra(task["env_extra"])`，旁路随响应出网 |
| 同文件 `takeover_context` | 同一 helper，同一旁路 |
| `src/domains/runtime/routes/events.py::get_event_detail` | `payload`/`agent_logs`/`result` 无嵌套脱敏 |

`env_extra.GRAPE_CUSTOM_ENV_ALLOW` 是 `name→value` 的 JSON 字符串，其值即注入任务环境的内容（含 `GRAPEKEY`/`GRAFANAKEY`/`OBS_SECRET_ACCESS_KEY`/`PRECHECK_PASSWORD`/`GL_TOKEN`）。

## 期望

1. **递归脱敏**：`_redact_env_value` 对 `str` 先 `json.loads`，解析为 dict/list 时按同一键名口径递归并 `json.dumps` 回填，值仍是字符串（响应契约不变）。
2. **普通文本原样**：不是 JSON 容器形态起手的字符串（含 `[code]` 前缀的失败
   结果文本）按原值返回，不整段打码；已判为 JSON 形态却解析失败的串按期望 6
   收口——日志按字节截断留下的半截 JSON 照样夹着明文凭据。
3. **值袋只回键名**：`GRAPE_CUSTOM_ENV_ALLOW` 的值为注入用取值、对排查无意义，读侧保留键名、值统一占位——按键名判定覆盖不到袋内单字母键（如 `A`）。
4. **占位符唯一**：内层同样使用 `REDACTED_PLACEHOLDER`（`[REDACTED]`）。
5. **事件详情同口径**：`get_event_detail` 的 `payload`/`agent_logs`/`result` 复用同一 helper 处理嵌套 JSON 字符串；顶层键是事件契约字段（如 `dispatch_receipt.idempotency_key`）不按键名打码。
6. **失败不回退明文**：解析/序列化异常按占位返回；嵌套 JSON 字符串的深度上界由显式环境变量 `GRAPE_ENV_REDACT_JSON_DEPTH`（正整数）配置，未配置或非法时不拍固定深度值，按保守语义对嵌套 JSON 容器整串占位 `[REDACTED]`（事件详情脱敏异常按空回显）；待测量分布见 `docs/issue-7542/pending-values.md`。

## 验收

1. `env_extra={"A":"[REDACTED]","GRAPE_CUSTOM_ENV_ALLOW":"{\"A\":\"s3cr3t\",\"PLAIN\":\"v\"}"}` 驱动 `/api/runtime/tasks/{id}/detail`：响应全文不含 `s3cr3t`，袋内键名（含 `PLAIN`）保留。
2. 多级嵌套（JSON 字符串再套 JSON 字符串）与 list 内含 JSON 字符串均不再回显明文。
3. `events detail`：payload 嵌套凭据字符串与 agent_logs 内嵌 JSON 均脱敏，顶层契约键不被误伤。
4. 实机抽查窗口内命中任务（`t_0b0a53aa5704` / `t_06d8370d9604` / `t_27973fcd5d88`）详情不含明文（`runtime task detail` 需 user_scope 凭据，由部署/QA 侧执行）。

## 范围

- 主改：`src/domains/runtime/engine/env_extra_security.py`
- 联动：`src/domains/runtime/routes/events.py`（补同口径脱敏）、`src/domains/runtime/routes/runtime.py`（调用点已复用 helper，不改契约）
- 用例：`tests/runtime/test_issue_7542_nested_env_redaction.py`

## 非目标

- 存储侧加密信封（#4444/#3770）、日志/落库口径（#7104）
- 凭据轮换与吊销（属用户管理域）