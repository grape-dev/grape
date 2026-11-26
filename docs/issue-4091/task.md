# Task — Issue #4091 任务拆解

| # | 任务 | 产出 | 验收 |
|---|------|------|------|
| 1 | 错误码与出站硬校验 | `src/kernel/repo_key.py`：`A2A_TARGET_*` 常量 + `outbound_repo_key_error()` | 纯函数单测：空键 / 非法 provider / bot 账号 owner 均被拒 |
| 2 | 解析单点结构化失败 | `src/domains/runtime/a2a_repo_scope.py`：`ResolutionError`、`resolution_source`、`probe_key`、`failure_warning()` | `grape_dev_bot/grape-skills` 解析失败且无 `defaulting to` |
| 3 | 失败终态落库 | `src/domains/runtime/event_store.py`：`record_a2a_resolution_failure()` | 事件 `failed` + payload 含 `error_code`/`repo_key`/`resolution_source`/`attempted_keys` |
| 4 | 入口 fail-fast | `routes/webhook.py`：`_repo_unregistered` 失败分支 → 终态 + 400；`managed_repos` 查表异常 fail-closed | 探测 `not_found` → `A2A_UPSTREAM_NOT_FOUND`；无证据 → `A2A_TARGET_NOT_MANAGED` 且不外呼 |
| 5 | 删除 defer 放行 | `routes/webhook.py::_authorize_a2a` | 未托管 + 无凭据 → 403 + `error_code` |
| 6 | 409 结构化 | `_a2a_skip_response` 补 `error_code`/`repo_key`/`resolution_source`/`idempotency_key` | 409 body 保留原始幂等键与理由，无改键分支 |
| 7 | 测试 | `tests/runtime/test_issue_4091_a2a_target_resolution.py` + 更新既有断言 | 5 类失败路径 + 回归用例全绿 |
| 8 | CI 门禁接入 | `.github/workflows/lint.yml` 新增本单套件 step（4091 / 3055 / 671 / 1691 / 2555 / agent_internal_auth） | PR 声明的用例计数可在 CI 复算 |
| 9 | 自审查 / PR / 交办 | 5 轴审查 + pre-pr 增量检查、PR、Issue 评论、A2A QA | 检查结论真实数字入 `actions[]` |

## 完成定义（DoD）

- `python3 -m pytest -q tests/runtime/test_issue_4091_a2a_target_resolution.py tests/runtime/test_3055_issue_ident_hardening.py tests/runtime/test_issue_671_a2a_repo_fallback.py tests/runtime/test_issue_1691_a2a_dispatch_status.py tests/runtime/test_issue_2555_a2a_skip_reason.py tests/runtime/test_agent_internal_auth.py --deselect tests/runtime/test_3055_issue_ident_hardening.py::test_guard_no_issue_int_or_isdigit_left` 全绿（与 CI step 同组命令；deselect 的是基线 `arch-weekly-11-ljt` 即失败的 #3055 遗留守卫——`src/domains/runtime/engine/service.py:4882/4889`、`src/kernel/prompt_builder.py:1219` 的行号与基线一致、本单未触碰这两个文件，见 lint.yml 注释）；
- `make lint` 与 `python3 scripts/check-arch.py` 通过；
- PR 指向 `arch-weekly-11-ljt`，body 含改动/测试/验收映射；Issue 评论告知 + A2A 交办 qa。