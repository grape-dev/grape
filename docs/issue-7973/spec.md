# Issue #7973 — 清理 src/ 中剩余的 datetime.utcnow() 调用

Target Branch: dev

## Objective
将 `src/` 中剩余的 `datetime.utcnow()` 清零，消除 Python 3.12 的 `DeprecationWarning`，并保持既有时间运算与序列化语义兼容。

## Scope (In)
- 主体 9 处（`src/domains/runtime/engine/direct_executor.py` 8 处、`src/domains/runtime/engine/agent.py` 1 处）已由基线 `#7463` 完成，rebase 后核验无残留。
- 本 PR 覆盖剩余 6 处联动调用点：`src/domains/runtime/im/devstage_client.py`、`src/domains/runtime/im/handler_async.py`、`src/domains/runtime/im/vod_handler_async.py`、`src/domains/runtime/pipeline/event_pipeline.py`、`src/domains/mgmt/routes/repos.py`、`src/domains/mgmt/routes/settings.py`。

## Out of Scope
- 不重构全局时间工具或时区体系；不改动其他 datetime 用法；不改接口契约。

## Acceptance Criteria
- `src/` 下不再残留 `datetime.utcnow()` 调用。
- 时间运算语义兼容，无 naive/aware 混用 `TypeError`。
- 本 PR 改动调用点的 `.isoformat()` 输出保持原有不带时区偏移的 UTC 字符串格式。
- 附属联动 6 处均有单元测试覆盖，相关单测与 `make lint` 通过。
