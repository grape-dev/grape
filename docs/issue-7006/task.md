# Issue #7006 任务拆解

| # | 任务 | 落点 | 对应验收 |
|---|------|------|----------|
| T1 | 共享重签实现：强制轮换 + 失败清空快照 token | `src/domains/runtime/engine/service.py`、`src/domains/runtime/routes/events.py` | 重签成功 / 人工重派语义不变 |
| T2 | 自动 requeue terminate 段补重签并回报 `token_reissued` | `src/domains/runtime/engine/takeover.py` | 重签成功 / 重签失败无废 token 起跑并归因 |
| T3 | `runtime_blocked` 归因：HTTP 状态 + 平台错误码 + CLI 子命令 | `src/domains/runtime/engine/stall_observe.py` | reason/detail 可定位 |
| T4 | 三条路径测试覆盖 | `tests/runtime/test_issue_7006_requeue_token_reissue.py` | 现有测试通过 + 新增覆盖 |