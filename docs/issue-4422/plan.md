# Issue #4422 方案设计（Plan）

## 核心：ensure_task_access(task_id, credential_id)

新增 `src/domains/runtime/task_access.py`，单条 join 取
`agent_tasks LEFT JOIN agent_runtimes`（+ 凭据行），在 env 组装之前完成
fail-closed 判定（顺序见 spec.md）。通过后才执行 `_collect_server_env`、
#990 会话令牌追加、#1745 场景校正、LLM 凭据注入；拒绝路径不组装任何 env。

- 拒绝响应固定 404 `{"detail":"not found"}`，不含 env/owner/credential 任何键；
- 拒绝时 warning 日志（task_id/credential_id/reason，不打印凭据值）；
- 指标：`runtime_task_access_denied_total{reason}`（reason ∈
  {cross_account, cross_runtime, task_not_found, credential_not_found}）+
  `runtime_task_access_legacy_runtime_total`（历史 runtime owner 退化放行，
  驱动 credential_id 回填清点）。惰性安装进 insight observability registry，
  prometheus 缺席时 no-op 降级。

## 同口径清点（worker 凭据认证、按 task_id 取数的端点）

| 端点 | 处置 |
|---|---|
| GET /tasks/{id}/env | 接入 ensure_task_access（主目标） |
| POST /tasks/{id}/start, /progress(+v2), /messages, /usage, /complete(+v2), /fail(+v2), /requeue, /skill-zip | 原先零归属校验（同类缺失）→ 全部接入 |
| GET /tasks/{id}/state | 任务存在时接入；不存在保留 `{"status":"not_found"}`（worker 看门狗依赖该值，404 会触发客户端 RuntimeGoneError 重注册链路） |
| POST /tasks/{id}/sandbox-status、POST/DELETE /tasks/{id}/proxy-token | 已有 `_check_task_access` BOLA 校验（沙箱迁移引入），维持现状；global 直通属 B/C 档收敛项 |
| GET /tasks/{id}/status、/detail、POST /cancel、/converge-event、/issues/takeover-context | `require_no_session_token` 会话级认证（非 worker 口径），不在本档 |
| task-logs | 无此路由；日志类数据经 /messages 上报 |

## 测试 seam

公开 HTTP 接口（TestClient 全链路，认证层 → 归属判定 → 响应），不测内部细节；
四凭据三 runtime 归属矩阵覆盖四拒绝分支 + 三放行分支 + 同口径端点回归 +
拒绝可观测性（日志/计数/幂等安装）。

## 风险与对策

- 正常路径回归：凭据 ↔ runtime 锚天然成立（register 按 credential_id 建
  agent_runtimes 行），同账号多设备由 user 锚放行；
- legacy runtime（credential_id 空）同账号放行 + 计数，不破坏历史任务执行；
- state 端点 missing 语义保留，避免 worker 看门狗误触发重注册。
