# Plan: Issue #5439 实现方案

## 改动
1. **锁层退避重试**（`src/kernel/db_lock_metrics.py`）
   - 新增 `DB_LOCK_COMPLETE_RETRY_BUDGET_S`（默认 30s）与 `complete_lock_retry()`；
   - `TrackedRLock.acquire` 在单次等锁预算耗尽后按 1s→2s→4s→8s→16s 退避重试，
     只重试锁获取，不重放业务分支，耗尽才抛 `LockAcquireTimeout`；
   - **预算口径 = 单请求剩余锁等待额度，退避 sleep 不计入**：`complete_lock_retry()`
     在入口建立请求级状态（`budget` + `consumed` + 绝对截止 `deadline`），该 impl 内
     所有顺序 acquire（任务快照 / `set_task_signal` / late-result / handoff append）
     共享同一 `consumed`，额度耗尽后退化为一次非阻塞尝试再失败——不再每次 acquire
     各重置一份 30s，多段叠加不会逼近网关超时；
   - 默认 30s + 单次等锁默认 5s 下五档全部可达（16s 档不再因 sleep 吃掉预算而永远
     走不到）；最坏总耗时 ≈ 30s（等锁）+ 31s（梯度 sleep）≈ 61s，**与 acquire 次数
     无关**，仍远小于网关 `proxy_read_timeout 300s`；
   - **约束（QA S2）**：五档全部可达要求单次等锁预算 `B=DB_LOCK_ACQUIRE_TIMEOUT_S`
     满足 `5×B < DB_LOCK_COMPLETE_RETRY_BUDGET_S`（默认 5×5s=25s < 30s）；把 B 调到
     ≥6s 时 16s 档不可达，须同步提高总预算；
   - 新增指标 `grape_db_lock_complete_retry_attempts_total`；预算耗尽的 ERROR 日志
     写入 `retries`（`extra.db_lock_retries`），便于复盘耗尽前试过的档数。
2. **收口路径接入**（`src/domains/runtime/routes/tasks.py`）
   - `self_complete_task` 外层用 `complete_lock_retry()` 包裹，业务实现移入
     `_self_complete_task_impl`，锁在临界区外全部走有界退避。
3. **503 语义**（`src/api/exception_handlers.py`）
   - `DB_LOCK_RETRY_AFTER_S` 默认 2s → 30s（env 可覆盖），响应体新增 `retryable=true`；
   - 这是**全局 LockAcquireTimeout 503 的统一默认**（不止 `/tasks/complete`），
     与 `retryable` 语义配套：任何入口耗尽等锁预算都给出可执行的退避秒数。
4. **幂等不被宽 catch 吞**（`src/domains/runtime/engine/service.py`）
   - `set_task_signal` 对 `LockAcquireTimeout` 重新抛出，避免耗尽时被记成 `already` 假成功。
5. **测试**
   - `tests/runtime/test_5439_concurrent_complete.py`：4 并发成功、瞬时拥塞退避成功、
     **4 并发持锁超过单次预算但落在总预算内 → 最终全部成功**（覆盖 Issue 描述的
     拥塞场景）、预算耗尽 503+Retry-After；
   - `tests/kernel/test_issue_5439_complete_retry.py`：退避梯度五档在默认预算下逐档
     可达（含 16s）、耗尽日志携带重试次数；
   - 扩展 `tests/api/test_issue_4295_lock_timeout_503.py`：默认 Retry-After 30–60s、`retryable`。

## T1 持锁窗口审计证据（为何本轮可不启用 T4 写入排队）
- `_self_complete_task_impl` 只在**短 SQLite 读/写**外持 `db_lock`：任务快照 SELECT、
  `set_task_signal` / `enrich_task_on_late_report` / `get_task` 的单行 UPDATE/SELECT、
  交接标记单行 UPDATE。锁内无 VCS/GitCode/IM/HTTP 调用、无跨表全仓扫描。
- 唯一的出站通知 `handoff_guard.notify_missing_handoff(...)`（`tasks.py:819`）在
  **任何 `with db_lock` 块之外**调用，通知成功后的标记写入才是短事务。
- 静态门禁 `python3 scripts/check_db_lock_external_io.py` 扫描全部 `with db_lock` /
  显式 acquire-release 块体（黑名单含 notify/vcs/gitcode/http/subprocess 等），在
  整棵 `src/` 上 **0 命中**；这是提交前门禁而非一次性排查。
- 既有回归 `tests/runtime/test_db_lock_critical_section_20261201.py` 覆盖长持锁
  边界，本 PR 复跑通过。
- 结论：收口锁内已无慢操作/外部 IO，剩余 503 来自多请求瞬时排队；有界退避重试即可
  收敛，故 T4「写入合并/单写者排队」本轮暂不启用，待压测/线上指标再决定。

## 单库拓扑下的认证读（QA P1）
- 目标部署含**单库拓扑**（`deploy/docker-compose.yml` / `.env.example` 默认
  `DEVOPS_DB_BACKEND=sqlite`），此时 mgmt 的 `session_token_by_sha` 经 `_any_cursor`
  回落进程主库并取 `db_lock`；多库（mgmt 自有 DSN）不触发。
- 认证依赖在路由 `complete_lock_retry()` 之外执行，不共享请求退避预算；但
  `inspect_session_token` 原先把 `LockAcquireTimeout` 宽 catch 成 `unknown`→401，
  会把「服务繁忙」误报成「认证失败」（客户端可能不再重试）。
- 修复：`inspect_session_token` 对 `LockAcquireTimeout` 原样抛出，经全局处理器返回
  `503 + Retry-After + retryable=true`，与收口路径同一 503 语义；认证读本身不重放，
  由客户端按 503 退避。单库拓扑该项为**语义纠正**而非预算豁免。
- 同类宽 catch 清理：`_self_complete_task_impl` 的 cancelled 分支（cascade resume
  探测）对 `LockAcquireTimeout` 同口径 re-raise，避免吞成 `already:true`。

## 不改动
- 存储引擎、任务终态模型、overwrite CAS、外部交接告警语义。
- CLI 侧 503 重试（另行跟踪）。