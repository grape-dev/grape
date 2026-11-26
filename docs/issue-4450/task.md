# Issue #4450 任务拆解（Task）

| # | 任务 | 产出 | 状态 |
|---|---|---|---|
| 1 | 需求文档 | `docs/issue-4450/spec.md` | done |
| 2 | 方案设计 | `docs/issue-4450/plan.md` | done |
| 3 | 指标模块 `src/kernel/issue_create_metrics.py`（Counter + install + observe + 归一） | kernel 新模块 | done |
| 4 | observability 注册 + `deploy/alerts.yml` 告警 `GrapeIssueCreateDedupFailed` | 可查询/可告警 | done |
| 5 | `issues_center.py`：`_dedup_upstream_status`/`_dedup_is_degradable`/env 参数 helpers | 分流基元 | done |
| 6 | `api_client.py`：`find_open_issue_by_title(exclude_number=)` 补查重钩子 | 端口扩展 | done |
| 7 | `issues_center.py`：`create_task_via_issue` 查重分支分流 + 降级 + trace_id 上移 + 响应带 `dedup_skipped` | A1/A2 | done |
| 8 | `issues_center.py`：后台补查重（async 线程包装 + onboarding 守护线程包装 + 关单回链） | 降级闭环 | done |
| 9 | `issues_center.py`：`create_standard_task` 同口径分流 + 降级 | 口径统一 | done |
| 10 | 测试 `tests/runtime/test_issue_4450_dedup_error_mapping.py`（T1–T10） | 回归防线 | done |
| 11 | 修 `tests/runtime/test_issues_api.py` GitHub bot 401 过期用例（T11） | 基线失败修复 | done |
| 12 | 回归：#3349/#3427/onboarding/d36 相关套件 + lint + check-arch | 全绿 | done |

## 待决策数值（登记）

- `DEDUP_RETRY_BACKOFF_SEC`（默认 1.0s）：退避重试间隔，待上游 403/超时 P99 复核；
- `DEDUP_RECHECK_DELAY_SEC`（默认 30s）：补查重延迟，待上游恢复窗口实测；
- 告警阈值 `>3/h`（`GrapeIssueCreateDedupFailed`）：按 24h 403×66 / 建单 502×4 量级取的初值，待一周实跑调参。
