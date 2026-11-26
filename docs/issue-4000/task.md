# Issue #4000 任务拆解

| # | 任务 | 文件 | 状态 |
|---|---|---|---|
| 1 | relay 入口 `ClientDisconnect` 收口（204 + INFO + 打点） | `src/domains/runtime/routes/runtime.py` | 完成 |
| 2 | 断连/打点/零回归用例（#4248 全局处理器口径复用既有用例） | `tests/runtime/test_issue_4000_trace_relay_client_disconnect.py` | 完成 |
| 3 | 需求/方案/任务文档 | `docs/issue-4000/{spec,plan,task}.md` | 完成 |
| 4 | 回归：既有 relay（#3699/#3749）与 #4248 用例 | `tests/runtime`、`tests/api`、`tests/insight` | 完成 |
| 5 | 自审查（5 轴 + 开源前置增量检查） | - | 完成 |
| 6 | 建 PR + Issue 评论告知 | - | 完成 |
| 7 | A2A 通知 QA 审查 | - | 完成 |
| 8 | 新增用例接入 CI 白名单（`lint.yml` / `check-all.sh`） | `.github/workflows/lint.yml`、`scripts/check-all.sh` | 完成 |
| 9 | 合入基线收敛：relay / stale-uid Counter 跨模块重导入复用同一实例（`DuplicateTimeseries` 不再把指标置空） | `src/domains/runtime/routes/runtime.py`、`src/domains/runtime/engine/stale_uid.py` | 完成 |
