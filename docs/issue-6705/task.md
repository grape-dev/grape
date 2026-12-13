# Task: Issue #6705

- [x] timeout_policy：root_cause 枚举 + total_budget 注入
- [x] scheduler：`_sweep_task_timeout` 服务端超时巡检
- [x] scheduler：no-progress 心跳存活有界升级分支
- [x] 收口诊断统一 root_cause（timeout / no_progress_heartbeat_alive / engine_death / worker_death）
- [x] failure_info：root_cause 透传与 timeout 归类
- [x] hwcloud_acp：环内超时与 total_budget 同源（快速路径）
- [x] 单测：超时独立收口 / 有界升级 / 不误杀 / 根因可读