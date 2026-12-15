# Issue #6146 Plan

1. `scheduler._create_execution(single_flight=True)` 用单条 INSERT…SELECT + NOT EXISTS
   同时判 autopilot_executions 非终态行与同任务活跃 agent_task，入库即单飞。
2. `_classify_poll_timeout` 按 started_at/status/最后有效消息归因三类错误码与文案。
3. `_poll_dispatched_completion` 在超时收口前执行最小运行时长保护，并按归因写任务/执行。
4. `queue_starve` 默认软 900s / 硬 1800s；`AUTOPILOT_POLL_TIMEOUT_SECONDS` 默认 5400s。
5. `scene_custom_env.CUSTOM_ENV_ALLOW_KEY` 承载本次注入的自定义变量名；
   scheduler/event_pipeline 写入，executor ACP 白名单按名放行。
