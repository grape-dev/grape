# Issue #5165 方案：活跃度双轨 + 分档超时 + 可续跑快照

Target branch: `weekly-mys`

## 目标
根治长任务被「静默窗口 / 无进展 sweep」误杀：活跃度判据从「仅 stdout」升级为
「进程存活 + 结构化心跳 + stdout」三轨，仅三者皆无才判无进展。

## 单一来源：`src/domains/runtime/engine/timeout_policy.py`
- 基准：静默窗口 600s / 任务超时 1800s。
- 心跳周期默认 30s，下限 10s / 上限 120s，且 ≤ silent_window/10。
- 无进展 stale 阈值 = 3× 心跳周期（默认 90s）。
- 分档：standard 1× / long 2× / xlong 3× / max 4×；优先级为
  任务级显式 env > skill > per-skill 配置 > 场景 > 仓库 > agent_type 兜底 >
  进程级全局 env > standard，任务级显式 env 最高且不重复乘档位。
- 部署级 `RUNTIME_TASK_TIMEOUT` / `AGENT_SILENT_WINDOW` 显式设置时优先于档位派生
  且不乘档位，但**不高于**任务级 env；超时项还低于 per_skill/per_repo/
  agent_defaults 配置（静默窗口低于任务级 env）。此时档位只影响未显式项，
  超时归因串标注 `overridden_by_env=...`，避免「tier=max + timed out after 3600」
  此类自相矛盾文案。
- 派发路径（`agent.py` / `cloud_worker.py`）解析后 `setdefault` 注入
  `RUNTIME_TIMEOUT_TIER` / `AGENT_SILENT_WINDOW` / `RUNTIME_TASK_TIMEOUT` /
  `RUNTIME_HEARTBEAT_INTERVAL` / `RUNTIME_STALE_WINDOW`，worker（executor）、
  ACP 全局超时与 scheduler 同源读取；档位倍率真实驱动静默窗口与任务超时。
- 任务超时统一由 `resolve_policy` 派生（任务 env > per-skill/per-repo 显式配置 >
  基准 × 档位），`resolve_task_timeout` 不再作为并行链路；`agent-default` 旧值
  （coding=7200）落在档位表 max（7200），其余 agent 落 long（3600），必要时用
  配置或任务 env 显式覆盖。

## 改动点
1. `executor.py`
   - 无 stdout 期间按心跳周期 `yield ("heartbeat", {...})`，落 task_messages；
     心跳作为「进程存活」信号提供**有界续期**（计入 `_silent_extend_cap`），
     **不重置**真实进展计时（`_last_output` / AC2），额度耗尽后仍走 -9 收尾。
   - 静默强杀收尾 `done` 增加 `progress_snapshot`（worktree diff / todo / 最后步骤）
     与超时归因（tier / silent_window / heartbeat）。
2. `scheduler.py`
   - `_sweep_no_progress_tasks` 双轨 AND 判据：仅「无 stdout 进展」且「无新心跳」
     才回炉；新 worker 用 stale 阈值（默认 90s），旧 worker 无心跳字段回退 stdout 口径。
3. `task_activity.py`
   - 新增 `last_heartbeat_epoch`（读 `type='heartbeat'`），供 sweep 判活。
4. `checkpoint.py`
   - 快照支持 `progress_snapshot` provider，超时收尾 result 可携带、重试可续跑。
5. `agent.py`
   - 超时 fail 文案追加归因（档位 / 静默窗口 / 任务类型）与 progress_snapshot。
   - 旧 worker 兼容：`HEARTBEAT_ENFORCE_AFTER` 默认关闭，缺失心跳字段不误杀。

## 兼容与回滚
- exit_code 枚举不变（-1 有尾输出 / -9 无输出）。
- 旧 worker 混跑窗口期内无心跳事件，scheduler 回退既有 stdout 口径。
- 所有新配置坏值静默回落默认，不拖垮主链路。
## QA 二轮复审修复（comment id=205529736）
1. **AC2 生产 -9 可达**：心跳不再重置 `_last_output`（真实进展），只作为「进程存活」
   信号并**计入 `_silent_extend_cap` 有界续期**；额度耗尽后由 `timeout_policy.silence_verdict`
   判 `silence_extend_cap_exhausted` 并走原 -9 收尾。新增真实 executor 级 -9 用例：
   无输出无心跳（窗口 0.1s / 额度 0）与心跳启用但额度耗尽（虚拟时钟）两种。
2. **AC4 开关接线**：`HEARTBEAT_ENFORCE_AFTER` 在 `_sweep_no_progress_tasks` 读取。
   默认关闭 = 旧 worker 缺心跳字段按未知回退 stdout 口径；打开（兼容窗口结束）后恢复
   #4902 `stall_verdict` 的 heartbeat_missing 回炉语义。
3. **AC3 归因测试**：新增 `timeout_policy.build_timeout_failure_message` 单一来源，
   `agent.py` 超时 fail 文案复用它；测试断言 `tier` / `silent_window` / `task_type`
   及 attempts/retries、progress_snapshot 均出现在文案中（覆盖 4 档 + 兜底 + 快照）。
4. **单一来源 / 双轨独立**：executor 终止判据改用 `timeout_policy.silence_verdict`；
   `task_activity.last_progress_epoch` 排除 `type='heartbeat'`，scheduler 的
   `no_activity`（真实进展）与 `_heartbeat_alive`（进程心跳）真正独立。
5. **#4902 语义变化说明**：原 `not _stall.get("stalled")` 短路在兼容窗口内会把「缺心跳
   字段」误当 stalled、与 AC4 冲突；现改为 AND 双轨 + 开关控制的 legacy 分支，
   **属有意收敛**（Spec Out of Scope 不再重复改 #4902 终态语义）。

## QA 三轮复审修复（comment id=205532601）
1. **分档超时真正接入运行时**：`agent.py` / `cloud_worker.py` 先 `resolve_policy` 再注入
   `AGENT_SILENT_WINDOW` / `RUNTIME_TASK_TIMEOUT`（及心跳/stale），worker 看门狗、
   executor 静默窗口、ACP 全局超时统一读该值；`_wrap` 任务超时改用 `resolve_policy`
   的 `task_timeout`，删除并行 `agent-default` 链路（long=3600，与归因同源）。
2. **归因与执行同源**：fail 文案 `timeout_attribution` 复用同一 `resolve_policy`，并以
   实际看门狗 `task_timeout` 作为兜底基准，不再出现「报 long 但执行 7200」。
3. **AC5 续跑接线**：`checkpoint.resume_context` 渲染 `progress_snapshot`
   （worktree diff / todo / last_step）；executor `done.progress_snapshot` 由
   `TaskCheckpoint.record_snapshot` 消费并落盘，重试续跑 prompt 可见上一轮工作。
4. **快照采集不阻塞事件循环**：`build_progress_snapshot` 的 `git diff --stat` 改为
   「缓存 + 后台线程限频刷新」（TTL 60s），事件循环线程立即返回上次结果。
5. **移除私有属性耦合**：provider 改用 `TaskCheckpoint.recent_events/recent_text`
   公共访问器，`step_count/tool_count` 由流式 `step_start`/`tool_use` 实时累计。
6. **scheduler 策略解析提到循环外**：`heartbeat_enforce_after`/策略模块在任务循环前
   初始化，心跳间隔按任务配置缓存，避免逐行重复 `resolve_policy`。

## QA 四轮复审修复（comment id=205535193）
1. **enqueue 不再钉死档位（S1 最高）**：`service._runtime_timeout_env_kv()` 不再对每个
   任务下发全局固定 `RUNTIME_TASK_TIMEOUT`（原 `setdefault` 会被 `resolve_policy` 当作
   任务级显式覆盖，四档任务超时均被钉死为同一全局值）。seam 保留为空 dict，任务超时
   由 worker `resolve_policy` 按 skill 档位派生；用户 env_extra / 部署 os.environ 显式
   值仍最高优先。新增「enqueue env + 四档」端到端用例断言 standard/long/xlong/max
   分别派生 1800/3600/5400/7200。
2. **cfg 缺省自动加载（S2 高）**：`resolve_policy` 顶部在 `cfg is None` 时先
   `load_timeout_config()`，再供 `resolve_tier` 与 per_skill/per_repo 分支使用。修复
   agent.py / cloud_worker.py / 看门狗 / executor 等不传 cfg 调用点导致
   per_skill/per_repo 显式超时（如 coding-cli-1=10800）静默失效的问题；新增
   per_skill/per_repo 自动加载用例。
3. **回收阈值同源（S3 中）**：`service._recover_cutoff_for_agent` 由
   `resolve_task_timeout`（agent_type 旧口径）迁移到 `timeout_policy.resolve_policy`
   档位口径，与 worker 看门狗同源，避免回收阈值与档位再次分叉。
4. **快照缓存有界（S4 低）**：`_DIFF_CACHE` / `_DIFF_INFLIGHT` 增加 `_DIFF_CACHE_MAX`
   LRU 上限（按刷新时间淘汰最旧 cwd），后台刷新线程用 `finally` 保证 inflight 释放。
5. **单一来源收敛**：生产代码不再调用 `resolve_task_timeout`（仅保留兼容读取与配置链
   测试），运行时任务超时统一由 `resolve_policy` 派生。

## QA 后续复审修复（commit e6008380d 后）
1. **注入路径进程 env 丢失（S1 中）**：新增 `timeout_policy.resolve_policy_for_injection`，
   `agent.py` / `cloud_worker.py` 注入点以 `os.environ` 为底叠加任务 env 解析，
   修复部署级 `RUNTIME_TASK_TIMEOUT` / `AGENT_SILENT_WINDOW` 被忽略、与看门狗
   （`resolve_policy(task=t)` 读 `os.environ`）同任务两套值的回归。
2. **scheduler stale 阈值同源（S2 低）**：`_sweep_no_progress_tasks` 直接取
   `resolve_policy(...)['stale_window']`，不再用 `derive_stale_window(heartbeat)` 重算，
   使服务端显式 `RUNTIME_STALE_WINDOW` 生效。
3. **文档同步（S3 低）**：本文件与 `task.md` 的心跳描述改为「有界续期、不重置静默计时」，
   与二轮修复（心跳不重置 `_last_output` / AC2）一致。
4. **回归**：`test_issue_5165_timeout_policy.py` 新增「`os.environ` 全局值在注入路径生效」用例。

## QA 五轮复审修复（commit 75c44ff21 后）
1. **超时归因同源（AC3 中）**：`agent.py` 超时 fail 文案不再传 `env={}`（DB claim 任务
   无 `env` 键时会静默忽略部署级 os.environ）；改为 `env=None`，任务 env 仍由 `task`
   内 `env` 字段读取，与看门狗 / 注入路径同一口径。归因 `silent_window` 不再与 executor
   实际生效窗口分叉。
2. **回收阈值同源（四轮 S3 回归，中）**：`service._recover_cutoff_for_agent` 改用
   `resolve_policy(..., env=None)`，与 worker 看门狗同样读取部署级
   `RUNTIME_TASK_TIMEOUT`；同步修正原「worker 不读 os.environ」的错误注释，消除
   `3600~7200s` 回收重派双跑窗口。
3. **注入块单一实现（S2 低）**：新增 `timeout_policy.apply_policy_env`，`agent.py` /
   `cloud_worker.py` 共用，避免两处 15 行注入代码漂移。
4. **scheduler 命名/死分支（S1/低）**：`_hb_interval_cache` → `_hb_policy_cache`
   （缓存的是整份 policy），删除 `resolve_policy` 恒返回 float 时不可达的
   `if _stale is None` 分支。
5. **显式 stale 钳制语义（S2 低，设计保留）**：`_eff_threshold = min(threshold, stale)`
   且外层先以 no_progress 阈值 `continue`，故显式 `RUNTIME_STALE_WINDOW` 大于
   no_progress 阈值时只能收紧、不能放宽；已在此注明，属有意设计而非漏读配置。
6. **回归**：`test_issue_5165_timeout_policy.py` 新增「部署级 env 下归因与看门狗同源」、
   `apply_policy_env` 注入用例；`test_obs_task_timeout_metric.py` 新增「部署级
   RUNTIME_TASK_TIMEOUT 下回收阈值跟随看门狗」用例。
