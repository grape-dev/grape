# Issue #7171 任务拆解

- [x] `src/kernel/landed_sha.py`：发起快照 / 落树核对 / 事件字段纯函数与处置模式。
- [x] `src/api/git_repo_api.py`：合入发起重读源分支 tip；引入 `_commit_tree_sha`；
      合入后判定 landed_sha 并把偏差写响应与合入日志。
- [x] `src/domains/runtime/pipeline/event_pipeline.py`：`pull_request_merged` 事件载荷
      补 landed_sha 对账字段。
- [x] 文档：`docs/openapi/10-git-repos.md` 补 landed_sha 口径。
- [x] 回归用例：快照早于 head（落树更旧）告警并回传真实 landed_sha；合入前源分支
      重推以发起 tip 为基准并显式记录偏差；`block` 模式阻断；事件载荷字段。
