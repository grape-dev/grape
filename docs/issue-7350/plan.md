# Issue #7350 — 实现方案

## 单一校验入口

`src/kernel/repo_key.py::sanitize_injected_repo_full_name` 是注入侧唯一判据：
剥 provider 前缀后按 `parse_repo_key` 方言切 owner/name，再用 `validate_owner_repo`
拒绝空段/多余路径/`.`/`..`；非法值登记指标并返回 `repo_key` 派生的合法全名。
各注入入口只调用它，不各自实现判断：

| 入口 | source |
|------|--------|
| `event_pipeline._repo_identity_env` | `event_pipeline` |
| `executor._fill_repo_identity_env` | `executor` |
| `takeover.build_bundle` | `takeover` |
| `cloud_worker._cloud_execute_task` | `cloud_worker` |
| `scheduler._execute_autopilot_agent` | `scheduler` |

## 指标

`src/kernel/repo_identity_metrics.py` 定义 `grape_repo_identity_invalid_total{source,provider}`，
由 `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`；
`provider` 走平台白名单，未知前缀折叠为 `other`，避免高基数。

## 回退降噪

`derive_repo_identity` 的回退 WARNING 接入 `src/kernel/log_dedupe.WindowDeduper`
（1h 窗口、`max_keys` 有界），key = `(非法取值, repo_key)`；窗口内第二条起只计数，
窗口滚动时补一条汇总。