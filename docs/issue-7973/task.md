# Issue #7973 — 任务拆解

- [x] 核验 `direct_executor.py` 8 处与 `agent.py` 1 处已由基线 `#7463` 完成
- [x] 替换 `devstage_client.py`、`handler_async.py`、`vod_handler_async.py`、`event_pipeline.py`、`repos.py`、`settings.py` 共 6 处联动调用点并补齐 `timezone` 导入
- [x] 新增回归测试 `tests/runtime/test_issue_7973_utcnow_cleanup.py` 覆盖残留扫描与联动 6 处格式/语义
- [x] 运行相关单测与 `make lint`
