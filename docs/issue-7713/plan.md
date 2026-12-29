# Issue #7713 Plan

1. 新增 `src/kernel/upstream_repo.py`：错误分类、结构化诊断包络、可达性探测、派发预检、补丁降级计划与观测出口。
2. git proxy / git-repo API 接入归一化：403 Project not found 归属 `upstream_repo_unavailable`；`VCS_ISSUE_MISSING` 保留既有 error_code 兼容并补充统一归类字段。
3. 失败归因与 `fail_task` 接入：终态写入结构化诊断（repo_key / http_status / vcs_error_code / ledger_vcs_mismatch / retryable=false）与 `patch_delivery`。
4. 派发前置预检接入 `dependency_check` / `event_pipeline`：确定不可达时阻断并给原因码，探测不确定时 fail-open。
