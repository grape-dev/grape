# Issue #6181 Plan：终态结构化字段与忽略错误码

- 开发基准分支：`weekly-mys`

## 方案概述
在 `src/api/a2a_dispatch_idempotency.py::check_issue_lifecycle` 的既有组合判定结果上，
派生并在**所有返回分支**统一回填 `terminal_type` / `gitcode_state` / `consistent` /
`recovery_action` / `ignorable` / `ignore_code`；`check_issue_state_consistency` 透传这些字段。
webhook 派发门禁把上述字段写入跳过响应 `extra`/`detail` 与可读 `message`/`hint`；
`src/kernel/repo_key.py` 新增 `A2A_ISSUE_TERMINAL_IGNORABLE` 结构化错误码。

## 字段映射
| 字段 | 取值 | 来源 |
|------|------|------|
| `terminal_type` | `closed` / `cancelled` / `invalid` / `` | 平台 `issue.status`（closed/done/completed→closed，cancelled/canceled→cancelled，invalid→invalid） |
| `gitcode_state` | `open` / `closed` / `unknown` | 既有 `vcs_state` 别名 |
| `consistent` | bool | `vcs_state` 明确时 `platform_closed == (vcs_state=='closed')`，`unknown`→false |
| `recoverable` | bool（既有，兼容） | 仅有漂移/取消可 force 恢复时为 true |
| `recovery_action` | `force_retry` / `reopen` / `ignore` / `manual` / `none` | 派生 |
| `ignorable` | bool | 不可恢复终态（`issue_closed`/`issue_closed_prematurely` 且 `recoverable=false`） |
| `ignore_code` | `A2A_ISSUE_TERMINAL_IGNORABLE` | `ignorable=true` 时给出 |

`recovery_action=reopen` 表示需人工重开 Issue 才能继续（真实关闭/提前关闭）；`ignore`
表示 invalid 等终态可直接忽略；`force_retry` 表示可 `force=true` 重发；`manual` 表示任务失败需人工排查。

## 改动点
1. `src/kernel/repo_key.py`：新增 `A2A_ISSUE_TERMINAL_IGNORABLE` 并纳入 `A2A_ERROR_CODES`。
2. `src/api/a2a_dispatch_idempotency.py`：
   - 新增 `_terminal_type_of` / `_apply_terminal_fields`；
   - `check_issue_lifecycle` 所有 `return out` 前调用 `_apply_terminal_fields`；
   - `__all__` 导出忽略错误码常量；`check_issue_state_consistency` 透出新增字段。
3. `src/domains/runtime/routes/webhook.py`：
   - 读取并透出 `terminal_type`/`gitcode_state`/`consistent`/`recovery_action`/`ignorable`/`ignore_code`；
   - `_A2A_SKIP_RESERVED_KEYS` 增加新键，防止 extra 覆盖；
   - `message`/`hint` 渲染结构化字段与忽略语义。
4. `help/api/12-a2a.md`、`help/api/openapi-baseline.json`：契约与示例更新。
5. `tests/api/test_issue_6181_a2a_terminal_structured.py`：组合覆盖。

## 兼容性与风险
- 保留 `skipped` / `error_code` / `reason_code` / 布尔 `recoverable`：既有测试与调用方不受影响。
- 新增字段只增不删，仅在终态拒单分支回读 GitCode state（既有行为），失败降级 `unknown`。
- 不改变终态判定规则；不新增外部调用。

## 测试
- 各终态类型（closed/cancelled/提前关闭）× 两态一致/不一致 × 可恢复/不可恢复。
- 断言响应含结构化字段、忽略错误码、force 对真实关闭不放行。
- 运行既有 `tests/api/test_issue_5990_a2a_state_drift.py`、`tests/runtime/test_issue_6047...`、
  `tests/runtime/test_issue_6102...` 保证不回退。