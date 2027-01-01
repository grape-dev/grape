# Issue #7840 任务拆解

1. 在 `pipeline_status.py` 实现 fields 解析校验与 summary/fields 共用投影纯函数。
2. 在 `routes/issues.py` 三端点接入 `summary`/`fields` 参数、统一 400 校验、默认兼容返回与契约描述。
3. 更新 `help/api/11-issues.md` 并再生契约制品。
4. 新增 `tests/runtime/test_issue_7840_issue_view_projection.py` 覆盖默认兼容、摘要模式、字段白名单、非法字段与 33 事件体量对比。
5. 运行相关测试、全量 `pytest -q`、lint 与七项门禁电池。