# Plan: Issue #6814 — caller 级 issue 读永久 403

## 方案概述
调用方退避与告警状态只留进程内，按 `(repo_key, operation)` 键控：`operation` 的数字段归一为 `_`，
避免 issue 号放大键基数；退避 1h，读成功即清键。**退避只对凭据域状态（401/403/422）建**，
404/410 是资源级（某条 issue 不存在），保持既有每 issue 语义、不建仓库级退避（否则一条不存在
issue 会把该仓其它 issue 读短路）。指标收集器下沉 `src/kernel`，由 insight 域注册进 `/metrics`。
403 分型只在 `detail` 增字段，不改 HTTP 状态。

## 改动点
| 模块 | 改动 |
|------|------|
| `src/domains/runtime/vcs/issue_poll_breaker.py` | 新增 caller 退避表/提示集合、`allow_caller_read` / `note_caller_recovery`；`note_caller_error` 每次失败计数指标、首次告警附归属人提示、置 1h 退避；`clear_cache` 同步清退避 |
| `src/domains/runtime/pipeline/event_pipeline.py` | `_vcs_get_issue` 在打上游前查退避（命中返回 `unknown`，fail-open 不变），成功读清退避 |
| `src/kernel/issue_read_caller_metrics.py` | 新增 `grape_issue_read_caller_fail_total{repo_key,status_code,operation}` 收集器与 operation 归一 |
| `src/domains/insight/observability/__init__.py` | 注册新收集器 |
| `src/kernel/credential_errors.py` | 新增 `SESSION_CREDENTIAL_TYPE_UNSUPPORTED`（403）、文案、`error_code+failure_layer` 组合判别表 |
| `src/api/git_repo_api.py` | `_repo_token` 凭据类型 403 的 detail 增 `error_code`（状态仍 403） |
| `tests/runtime/test_issue_6814_caller_backoff.py` | 退避/恢复/429/指标/一次性提示/403 分型 |

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 退避状态落点 | 进程内存 + 键级节流 | 403 属调用方凭据现象，跨进程共享收益低；不得写仓库级台账（#3759） |
| operation 标签 | 数字段归一为 `_` | 控基数，禁止 issue 号进指标/退避键 |
| 指标实现 | kernel 定义收集器 + insight 注册 | 与仓内既有 metrics 模块同口径，install 前 no-op |
| 403 分型载体 | `detail.error_code` | 改状态码会破坏既有 403 契约与调用方判断 |