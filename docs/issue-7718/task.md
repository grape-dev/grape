# Issue #7718 任务拆解

| 项 | 状态 | 落点 |
|---|---|---|
| 事件聚合读数（在途/最近失败/当前 seq/as_of） | 完成 | `src/domains/runtime/issues_center.py` |
| `issues status get` 主状态在途优先与出参透传 | 完成 | `src/domains/runtime/routes/issues.py` |
| 历史 failed + running、重派刷新、无在途回归测试 | 完成 | `tests/runtime/test_issue_7718_issue_status_inflight.py` |
