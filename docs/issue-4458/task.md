# Issue #4458 任务拆解

- [x] C1 `exception_handlers` 异常日志四项 + request_id 兜底
- [x] C2 `webhook_inbox.record_webhook_failure`（锁外短事务 last_error/attempts）
- [x] C3 `/webhook/gitcode` 5xx 路径落库
- [x] A1 `kernel/service_lifecycle`（boot_id / 三路退出 / 优先级去重）
- [x] A2 启动序列追加 boot_id；event lifespan + main 入口接线
- [x] A3 请求中间件记录最后请求；退出记录带最后持锁
- [x] B1 `background_owner` / `owner_kind` / `last_hold_snapshot`
- [x] B2 超预算栈采样限流 + 截断
- [x] B3 `segmented_hold` / `run_in_segments`，inbox purge 分段 + to_thread 命名
- [x] D1 `deploy/alerts.yml` 三类规则；`deploy/loki-rules.yml` 查询口径
- [x] T1 kernel/runtime/deploy 新测试
- [x] V1 `make lint` + `python3 scripts/check-arch.py` + 现有锁/收件箱测试全绿