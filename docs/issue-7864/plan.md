# Plan: Issue #7864

1. 批量消除 `/api/takeover/sessions` 的 skipped dispatch 计数 N+1：在 takeover owner 模块实现 `skipped_dispatch_counts`，路由一次批量回填；公共门面转发。
2. 将 `/api/pipeline/{owner}/{repo}` 读路径迁出 `db_lock`：通过 `read_cursor_for("runtime")`（持锁时回落 `cursor_for`）执行纯读查询；`_attach_trace_origins` 使用免锁 reader。
3. 在 `/api/scenes/with-pipeline` 复用请求级缓存，降低多场景多节点的重复技能解析与 scope 判定成本；保持既有分页/字段契约。
4. 保持 `_attach_node_scope_checks` 向后兼容（可选缓存入参），不改变已有调用点行为。
5. 回归验证：takeover 批量计数语义与冻结边界、pipeline 窗口/执行态、场景列表分页与 ready 输出。
