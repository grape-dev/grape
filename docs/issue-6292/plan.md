# Issue #6292 — 方案设计

## 1. 网关被动健康检查（止血）
- `deploy/nginx-grape.conf` / `-cluster.conf` / `-compose.conf` / `-four-process.conf`
  中所有非 worker 上游的每个 peer 增加 `max_fails=2 fail_timeout=10s`（对齐 worker）。
- 同址双 peer 失败计数按 peer 摊派：2 次连续失败请求（每次 tries 2 各打一个 peer）
  即可把两个 peer 都置 down；`fail_timeout=10s` 后自动恢复探测。配置注释写明该语义。
- 不改变 #3847 的 `proxy_next_upstream`、`keepalive`、location 级 `Connection` 重设。

## 2. `/faro/collect` 降级
- RUM 遥测 best-effort：上游连接异常或返回 5xx → 204（已接收并丢弃），日志
  `reason=upstream_unavailable`；2xx/4xx 仍透传（4xx 是上报体语义）。
- 不改变未配置 `GRAPE_FARO_UPSTREAM` 时的 503 disabled feature-off 语义。

## 3. auth send-code 可判别口径
- `verification.send_failure_status/ reason`：限流码→429，其余→503；
  `CODE_STORE_FAILED→store_unavailable`，其余→`upstream_unavailable`。
- `grape_auth._email_not_configured(scene)`：provider 未配置 503
  `EMAIL_NOT_CONFIGURED` + `reason=provider_unconfigured`。
- `grape_auth._raise_send_code_failure(verdict, scene)` 接管 6 个发码端点 +
  oauth associate；`email_change` 领域服务同步分流（旧实现硬编码 429）。

## 4. 500 端点分类
- `exception_handlers.is_db_busy_error`：识别 SQLite `database is locked/busy` 与
  MySQL `1205 lock wait timeout / 1213 deadlock`。
- 全局兜底命中 DB 繁忙 → 503 + `Retry-After` + `reason=db_busy` + request_id，并用
  `log_api_error` 落完整堆栈；其它异常仍 500（不掩盖真实缺陷）。
- 覆盖 sandbox-templates / llm-credentials(/repo) / plugins/install 的 DB 写锁竞争形态。

## 测试
- `tests/contracts/test_issue_6292_upstream_drain.py`：四模板参数语义 + `nginx -t` +
  真实 nginx 同址双 peer `max_fails` 摘流行为。
- `tests/insight/test_issue_4248_faro_client_disconnect.py`：新增/更新 204 降级用例。
- `tests/mgmt/test_issue_6292_send_code_distinction.py`：错误码/日志/状态映射。
- `tests/api/test_issue_6292_db_busy_503.py`：DB 繁忙→503，普通异常仍 500。