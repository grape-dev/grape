# Issue #7542 方案：脱敏口径下沉到 `_redact_env_value`

## 判据落点

一条 helper 链在 `env_extra_security.py` 内闭合，读侧各回显面只取这一条：

- `redact_env_extra(env)`：整个 env 快照（task detail / takeover-context）。
- `redact_nested_secrets(value)`：结构化容器里的嵌套 JSON 字符串（events detail 的 payload / agent_logs / result）。

## `str` 值的三条分支

1. 不是 JSON 容器形态起手（`{` 起手，或 `[` 后紧跟 `{`/`[`/`"`/数字/`-`/`true`/`false`/`null`/`]`/空白）→ 原值返回。普通说明文字与 `[code]` 前缀的失败结果文本不是凭据载体，整段打码会让读侧不可读。
2. 解析为 dict/list → 按 `is_sensitive_env_key` 键名口径递归，`json.dumps` 回填（保持 JSON 字符串类型，契约不变）。
3. 解析失败（截断/畸形）或序列化异常 → `[REDACTED]`。fail-closed：已判为 JSON 形态的串里可能就夹着明文凭据，不因异常把原值回吐。嵌套深度上界来自显式环境变量 `GRAPE_ENV_REDACT_JSON_DEPTH`（正整数）：配置后 `depth >= 上限` 收口为 `[REDACTED]`；未配置或非法值时不拍固定数字，嵌套 JSON 容器（`depth > 0`）整串收口为 `[REDACTED]`，待实测分布登记在 `docs/issue-7542/pending-values.md`。

## 值袋 `GRAPE_CUSTOM_ENV_ALLOW`

袋内是场景自定义字段的取值，注入时由执行侧读取，读侧排查只需要键名。按键名判定覆盖不到 `A` 这类单字母键，故 `ENV_BAG_KEYS` 命中时：dict 形态保留键名、值统一占位；名字列表形态只保留字符串项（非字符串项不是名字，不进读侧回显）——列表是名字清单，不含值。

## events detail 的边界

顶层 payload 键是事件契约字段，`dispatch_receipt.idempotency_key`、`_pr_review_dedupe_claim_token` 这类键含 `key`/`token` 却不是凭据，按键名打码会破坏读侧消费方。因此 `redact_nested_secrets` 只递归可结构化的字符串值，顶层键不动——env 快照正是以 JSON 字符串内嵌在 payload/agent_logs 里。

## 调用点核对

`runtime.py` 的 `get_task_detail` / `takeover_context` 已各自调用 `redact_env_extra`，递归生效后自动覆盖，不改响应契约。

## 回归

`tests/runtime/test_issue_7542_nested_env_redaction.py` 走真实端点：task detail（值袋、多级嵌套、list 内 JSON 字符串、普通文本原样、截断串、默认保守收口、非法深度配置、显式配置深度上限）、takeover-context 同口径、events detail（payload/agent_logs/result 脱敏且顶层契约键不被误伤）。