# Issue #6292 — 任务拆解

- [x] T1 网关：四份 nginx 模板 mgmt/event/insight 上游补 `max_fails=2 fail_timeout=10s`
- [x] T2 网关：契约用例（参数语义 / nginx -t / 真实摘流行为）
- [x] T3 `/faro/collect`：上游异常与上游 5xx 降级 204 + reason 日志，更新用例
- [x] T4 auth send-code：失败分流 429/503 + 错误码 + `reason` 结构化日志
- [x] T5 DB 繁忙（locked/1205/1213）全局降级 503 + Retry-After + `reason=db_busy`
- [x] T6 针对性测试 + lint + check-arch
- [ ] T7 SRE 回填：master-005 `127.0.0.1:38081` 进程存活/重启计数/端口监听与
      db_lock 采样，确认与 #6256 同源性（作为验收证据，不属代码交付）