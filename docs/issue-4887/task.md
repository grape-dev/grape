# Issue #4887 — 任务拆解

1. [x] 新增 `src/kernel/assembly_selfcheck.py`：端口/模块自检 + 异常归因。
2. [x] `server_common.init_process_db` 接入启动期自检（模块缺失 fail-fast）。
3. [x] `webhook.a2a_endpoint` 派发前预检：结构化 503 + failed 事件归因。
4. [x] `_require_card` 保留底层异常归因，`PortNotBound` 带端口/模块/首帧。
5. [x] `failure_info` 扩展可选归因字段；通用上游错误分类。
6. [x] `a2a_dispatch` / `_fail_event` 派发异常归因落库。
7. [x] worker `MANIFEST` 补 `src/api/pipeline_status.py`；打包期覆盖校验。
8. [x] 回归测试 `tests/runtime/test_issue_4887_assembly_selfcheck.py`。