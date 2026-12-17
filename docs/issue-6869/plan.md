# Issue #6869 · 方案

## A 归因透传

`_cascade_event_terminal_impl` 在算收敛结论**之前**读一次事件既有 `failure_info.phase`
（唯一一次读取，结果同时用于 `_comp_reason` 与 `_phase_hint`，不再二次查库）：

- `_comp_reason = failure_phase or (prev_phase if prev_phase == cascade_converge) or 挂起原因`
  → 合成结论走 `系统补偿` 前缀并追加 `未收敛原因=cascade_converge`；
- 已带 `CASCADE_CONVERGE_FAILED` 的事件写回 `error_code=CASCADE_CONVERGE_FAILED`、
  `original_report_missing=false`，即归因自证（不再被当成「原始回报丢失」）；
- `converge_terminal` 与 `update_task_status`、sweeper 三条入口共用同一实现，天然同口径；
- `is_sourceless_compensation` 对显式未收敛归因（`phase=cascade_converge` /
  `error_code=CASCADE_CONVERGE_FAILED` / result 里的 `未收敛原因=cascade_converge`）返回 False。
  既有命中规则不变，只新增这条短路。

## B 锁类退避

- `cascade.is_db_lock_error()` 只认 1205/1213（错误码或「lock wait timeout」/「deadlock found」
  文案）；缺列、错配等恒定失败照旧按计次耗尽，不被拖进锁预算。
- `cascade.lock_retry_total_seconds()` / `lock_retry_delay()` / `lock_retry_attempts()`
  （env `CASCADE_LOCK_RETRY_SECONDS`，默认 30s；单次 0.5s→封顶 5s；次数上限 8）。
- `service._cascade_retry_decision()` 是按 seq 的单点判据：锁类走墙钟预算，非锁类走
  `atomic_retry_attempts()`；它只算时长**不 sleep**，sleep 由调用方在 `db_lock` /
  `event_lock` 之外执行（三条入口同一函数，保证锁内无新增等待）。
- `_persist_cascade_failure_phase` 在调用方的持锁窗口内**只尝试一次**（每次 UPDATE 都可能
  等满 `innodb_lock_wait_timeout`，锁内重试会让单次持锁成倍增长）；失败后由调用方提交、
  释放 `db_lock`，再走 `_persist_cascade_failure_phase_deferred` 的独立短事务按锁类墙钟
  预算重试，退避 sleep 在锁外。最终失败升为 `obs_failed{stage=cascade_failure_phase}` +
  ERROR 日志；`cascade_converge_metrics.FAIL_STAGES` 增补该阶段。

为什么不是「拉长每一次的锁等待」：`#6864` 的 151s 持锁不在本单修，靠「任务终态必定提交 +
归因落库」兜底；预算只决定是否再试一次。

## C 自检分桶

`audit_sourceless_cascade_compensations` 逐行分类：

| 桶 | 判据 | 含义 |
|---|---|---|
| `lock_aborted` | `cascade.is_lock_aborted_compensation()` | 任务已终态、事件终态写被行锁打断，已有显式归因 |
| `unattributed` | `is_sourceless_compensation()` | 真正无源（回归信号，ERROR 级） |
| `deploy_lag` | `build_deploy_state()=deploy_lag` | 构建版本落后于期望（「修复未部署」） |
| `build_unknown` | 构建或期望版本无法定序 | 无法判定部署状态（不得出现「未部署」） |

构建版本复用 `src/api/code_version.current_code_version()`（`/api/health` 已暴露同源值）；
期望版本优先取显式覆盖 `GRAPE_EXPECTED_CODE_VERSION`，否则取部署脚本写入的
`meta.min_code_version`（与 DB 同源，多节点一致）。比较按版本串的数值点分前缀定序：
构建**更新**（热修/预发）判 `deployed`，只有构建更旧才是 `deploy_lag`。指纹形态（`fp-`）
无法映射 commit，一律 `build_unknown`——这正是生产 `code_version=fp-f20f9ce9a775`
被误报成「未部署」的由来。

四桶互斥：未被锁类打断的无源补偿按构建结论落入 `unattributed` / `deploy_lag` /
`build_unknown` 其中**一个**，不再把同一批 seq 重复计入两桶。

## 风险

- 锁类预算上调会放大锁争用：已由「锁外 sleep + 总预算上限 + 次数上限」约束；
- 新增一次 `failure_info` 读取在 prepare 段（同一行、同一事务内），不增加持锁时长。