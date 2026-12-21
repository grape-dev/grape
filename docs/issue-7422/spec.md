# Issue #7422 — worker 分支守卫锁库只读 fail-open

## 目标
worker 上 `grape git push` 的 pre-push 分支守卫在锁库只读时不再静默 fail-open：
租约切到 worker 本地可写降级库继续续租/漂移校验，同时把降级原因
`reason_code=lock_store_readonly` 显式写入 stderr、任务日志与审计事件
`branch_guard_fail_open`，使推送结果可被程序与人判定为「守卫降级」。

## 范围
- In：R0 只读锁库实测证据、R1 锁库只读时的 worker 本地可写续租路径、
  R2 出口显式降级标记与原因码双通道、R3 复用 #7196 的
  `branch_guard_fail_open` 事件通道与原因码口径、R4 三变体回归。
- Out：不改 `distributed_locks` 表结构与迁移本体（归 #7196），不重做 push
  全链路，不改业务仓分支保护，不新增第二套审计事件名。

## R0 只读锁库实测证据（2026-12-18，本机 worker 运行树）
| 测量项 | 实测值 |
|---|---|
| 守卫默认锁库路径 | `/opt/grape/data/sessions.db`（`src/kernel/session_manager.py::default_db_path()`，未注入 `DEVOPS_DB_PATH` 时按 worker 安装根解析） |
| 文件属主/权限 | `root:root`，file mode `0644`，size 4096 |
| 目录属主/权限 | `/opt/grape/data` `root:root`，dir mode `0755` |
| 挂载选项 | `/` → `ext4 rw,relatime`（本机可写；反馈环境为平台侧只读挂载/权限拒绝） |
| SQLite journal | `PRAGMA journal_mode = wal` |
| 连接参数 | `PRAGMA query_only = 0`（`sqlite3.connect(path)` 默认读写） |
| WAL/SHM 可写性 | `sessions.db-wal` 230752B / `sessions.db-shm` 32768B，均 `0644 root:root`，位于同一 `/opt/grape/data` 目录；目录不可写时 WAL/SHM 无法创建/更新 |
| 表存在性 | 该 worker 本地库无 `distributed_locks` / `branch_guard_state`（同时存在 #7196 缺表因，故出口需区分两因） |

只读复现（临时副本，形式与反馈 45221 一致）：
- `sqlite3.connect("file:<copy>?mode=ro", uri=True)` 执行 INSERT →
  `OperationalError: attempt to write a readonly database`，`sqlite_errorcode=8`
- 可写连接 `PRAGMA query_only=ON` 后 INSERT → 同上
  `OperationalError: attempt to write a readonly database`，`sqlite_errorcode=8`

## R1 取舍（worker 侧可写续租 vs 主控代理租约）
选择 **worker 侧可写续租**：主锁库只读时由 runtime 域锁原语把租约与
`branch_guard_state` 切到 worker 本地可写 SQLite 降级库
（`$TMPDIR/grape-branch-guard/locks-<uid>.db`，`GRAPE_BRANCH_GUARD_LOCK_DB`
可覆盖）。理由：不新增主控 API/鉴权面；钩子进程仍走
`src.kernel.lock` → kernel `pipeline` 端口 → runtime `distributed_locks` 原语，
协议只留一份；降级库路径在数据卷/工作树之外，不依赖挂载可写（#7417 收窄
configs 挂载只读后仍可用）。影响面：跨 worker 互斥在降级期内退化为本机互斥，
由 `reason_code=lock_store_readonly` 与审计事件显式标记，主锁库恢复可写后自动
回到共享库语义。

## R2 出口收口
- 锁库只读（SQLite READONLY / 只读事务 / 只读权限）识别为
  `reason_code=lock_store_readonly`，与缺表 `schema-missing`、依赖缺失
  `dependency-unavailable`、普通运行时异常 `runtime-error` 区分。
- 推送结果不再无标记放行：stderr 输出 `[DEGRADED]` +
  `reason_code=lock_store_readonly` + `exception_type`；任务日志写结构化 JSON；
  审计事件写 `branch_guard_fail_open`（`fail_open=true`、
  `allow_result=degraded_allowed`）。
- 降级库同样不可用时仍保持 `DEGRADED` 显式标记放行（不静默、不长期阻断整环境
  推送），并在 stderr 给出恢复指引。

## R3 与 #7196 通道一致
事件名 `branch_guard_fail_open` 与原因码口径沿用 #7196 PR #4080 已登记实现，
本单只在审计白名单登记一次并自带最小实现；#4080 合入后去重只留一套。

## 验收
- [ ] 只读锁库：推送结果可判定（DEGRADED + `reason_code=lock_store_readonly`
      进 stderr / 日志 / 审计事件）
- [ ] 正常可写：租约获取/续期/互斥/漂移判定 PASS，不标降级、不写 fail-open 审计
- [ ] 表缺失变体保持 fail-open 且 `reason_code=schema-missing`（#7196 兼容）
- [ ] 不改表结构/迁移本体；不新增第二套事件名
