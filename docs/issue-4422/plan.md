# Issue #4422 方案设计（Plan）

## 核心：ensure_task_access(task_id, credential_id)

新增 `src/domains/runtime/task_access.py`，锁内 2 条点查（任务 join 引擎 + 凭据行）取
`agent_tasks LEFT JOIN agent_runtimes`（+ 凭据行），在 env 组装之前完成
fail-closed 判定（顺序见 spec.md）。通过后才执行 `_collect_server_env`、
#990 会话令牌追加、#1745 场景校正、LLM 凭据注入；拒绝路径不组装任何 env。

- 拒绝响应固定 404 `{"detail":"not found"}`，不含 env/owner/credential 任何键；
- 拒绝时 warning 日志（task_id/credential_id/reason，不打印凭据值）；
- 指标：`grape_runtime_task_access_denied_total{reason}`（reason ∈
  {cross_account, cross_runtime, task_not_found, credential_not_found}）+
  `grape_runtime_task_access_legacy_runtime_total`（历史 runtime owner 退化放行，
  驱动 credential_id 回填清点）。惰性安装进 insight observability registry，
  prometheus 缺席时 no-op 降级。[PR #2326 审查修复 S1] 指标名补 `grape_`
  前缀对齐全仓 Counter 命名规范。

## 同口径清点（worker 凭据认证、按 task_id 取数的端点）

| 端点 | 处置 |
|---|---|
| GET /tasks/{id}/env | 接入 ensure_task_access（主目标） |
| POST /tasks/{id}/start, /progress(+v2), /messages, /usage, /complete(+v2), /fail(+v2), /requeue, /skill-zip | 原先零归属校验（同类缺失）→ 全部接入 |
| GET /tasks/{id}/state | 任务存在时接入；不存在保留 `{"status":"not_found"}`（worker 看门狗依赖该值，404 会触发客户端 RuntimeGoneError 重注册链路） |
| POST /tasks/{id}/sandbox-status、POST/DELETE /tasks/{id}/proxy-token | 已有 `_check_task_access` BOLA 校验（沙箱迁移引入），维持现状；global 直通属 B/C 档收敛项 |
| GET /tasks/{id}/status、/detail、POST /cancel、/converge-event、/issues/takeover-context | `require_no_session_token` 会话级认证（非 worker 口径），不在本档 |
| task-logs | 无此路由；日志类数据经 /messages 上报 |
| POST /runtimes/{runtime_id}/recover-orphans | **[PR #2326 审查修复 Spec-2 显式登记]** 按 runtime_id（非 task_id）取数的写型端点：任意合法凭据可对任意 runtime_id 触发回炉/强制失败他人任务，属同类 BOLA。按 Spec 字面口径（按 task_id 取数）在口径外，不判 blocker；与 ensure_task_access 的签名（task_id, credential_id）不同构，需要 runtime_id↔credential_id 归属校验原语，**另立单跟踪**（B 档收口）。A 档不动该端点：recover-orphans 由 worker 启动/重注册时自调（自愈链路），加校验需先核对 worker 重注册时 runtime_id 与凭据的绑定链，避免破坏自愈。 |

## v2 端点校验顺序（[PR #2326 审查修复 Spec-1]）

complete-v2/fail-v2/progress-v2 在 `_validate_task_engine_uid` **之前**先走
`ensure_task_access`：uid 校验的 403 TASK_ENGINE_UID_MISMATCH 会泄露任务存在性
与真实 engine_uid，归属校验（404 与任务不存在同形）必须先行；归属通过的调用方
uid 不符仍按 #1011 语义 403（合法 uid 守卫不吞）。

## 测试 seam

公开 HTTP 接口（TestClient 全链路，认证层 → 归属判定 → 响应），不测内部细节；
四凭据三 runtime 归属矩阵覆盖四拒绝分支 + 三放行分支 + 同口径端点回归 +
拒绝可观测性（日志/计数/幂等安装）。

## 风险与对策

- 正常路径回归：凭据 ↔ runtime 锚天然成立（register 按 credential_id 建
  agent_runtimes 行），同账号多设备由 user 锚放行；
- legacy runtime（credential_id 空/0：本机直连引擎或历史空值行）同账号放行 +
  计数、跨账号拒绝——**[PR #2326 审查修复 Spec-3] 规则 4 的 owner 退化不限
  scope**（此前实现收窄为仅 scope==user）：register upsert 键为
  (credential_id, name)，legacy 行不会回填自愈，若按 scope 收窄，存量
  global/repo scope 的 legacy 行任务将全线 404（生产破坏）。凭据 owner_name
  由服务端派生自创建者登录名（create_runtime_credential 不可选），不可伪造，
  可安全作为 legacy 行的归属锚；跨 runtime 的 global 家族互通行不因此放开
  （非 legacy 行依旧走规则 5 cross_runtime 拒绝）。legacy 放行计数
  `grape_runtime_task_access_legacy_runtime_total` 驱动存量
  credential_id 空行清点回填；
- state 端点 missing 语义保留，避免 worker 看门狗误触发重注册。
