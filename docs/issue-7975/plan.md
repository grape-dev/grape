# Plan: Issue #7975

## 读路径

`get_efficiency_board` 的 `obs_llm_usage` 聚合查询通过 `with reader("insight") as c:` 执行，块外完成 `dashboard_task_issue_rows` 跨域回链与内存聚合；既有异常降级与统计口径不变。

## 写路径

`latency.py` 移除顶部 `session_manager` 导入；清理函数与批量插入各自在同步函数内调用 `db, _lock = db_pair("insight")`，同一线程内完成 cursor/execute/commit，`report_latency` 用 `await asyncio.to_thread(...)` 调用，锁变量不命名为 `db_lock`。

## 基线

先用脚本 `--update-baseline` 重生成两份基线，再分别复跑 `--check` / 检查确认通过。