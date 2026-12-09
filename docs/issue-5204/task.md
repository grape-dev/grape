# Task: Issue #5204 — PR head 重解析

- [x] 新增 `pr_resync.py`：push 提取 / 重解析判定 / head 同步告警 / push tip 缓存
- [x] `event_types.py` 暴露 push 判定单点入口
- [x] `run_pipeline` push 事件记录权威 tip（fail-open）
- [x] `pulls get` head.sha 失配重解析 + stale 告警
- [x] `pulls files` 失配 compare 重取 diff + 显式告警
- [x] 新增 `POST /pulls/{number}/refresh` 显式刷新入口
- [x] 新增 `tests/api/test_issue_5204_pr_head_resync.py`（14 例）
- [x] `make lint` / `scripts/check-arch.py` 通过