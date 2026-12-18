# Issue #6810 任务拆解

- [x] 指标：`grape_business_api_task_env_inject_fail_total{reason}` + `observe_task_env_inject_fail`。
- [x] 解析期归因：`_resolve_business_base` 空基址分支回填 no_candidate / candidates_rejected，
      `resolve_task_server_env` 每次注入计一次。
- [x] 派发前闸门：`enqueue_task` 单一收口——缺 `GRAPE_SERVER_URL` 时补解析注入，
      `block_task_env_inject_failure`（漏注入 = 空且无 degraded）覆盖全部入队入口。
- [x] 读取侧守卫：`ensure_task_business_base_env` 计入 missing / degraded。
- [x] `task_env_inject_failed` 纳入 `create_task_metrics.FAIL_REASONS` 固定枚举。
- [x] 回归测试：`tests/runtime/test_issue_6810_server_url_inject_before_dispatch.py`
      （含真实 resolve→gate 行为级：漏注入不建 task、事件置 failed）。