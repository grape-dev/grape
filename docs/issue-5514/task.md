# Task Breakdown: Issue #5514

| # | 任务 | 状态 |
|---|------|------|
| 1 | 新增 `src/kernel/sha_snapshot.py`（sha 等值单一实现 + 快照/失配/non_ff/conflict 基准） | ✅ |
| 2 | `pulls get` 同响应返回 head/base（默认结构兼容） | ✅ |
| 3 | 派发 payload 写入 target_base_sha 快照与回显字段 | ✅ |
| 4 | 失配标记 base_sha_mismatch + 新快照重派 | ✅ |
| 5 | 任务 env / prompt 透传快照基准 | ✅ |
| 6 | merge readiness 快照失配 + non_ff 拦截；合入路径账本自动取快照 | ✅ |
| 7 | 对齐清空失配标记 / 首次 unresolved 卡片态；补集成测试并跑存量测试 | ✅ |
