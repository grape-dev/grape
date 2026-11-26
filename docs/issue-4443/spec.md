# Spec：池内无可认领引擎时任务永久 queued（Issue #4443）

> 来源：Issue #4443（P1 可用性）+ issue agent 已发布 Spec 评论 | 2026-11-26

## 目标

让「标签匹配 ∧ scope 覆盖」后候选为空的池任务不再静默滞留 `queued`：

1. 结构性不可满足（全库无该 tag 能力引擎 / 有 tag 但无一条 scope 覆盖本任务）→ 派发入口立即 `failed`，落结构化原因；
2. 瞬态不可用（有可覆盖引擎但离线/满载/低健康分）→ 交排队龄期扫描：软阈值一条 WARN + 指标 +1（只告警一次），硬阈值自动 `cancelled`；
3. 场景保存期提前暴露：节点声明的角色在本池无任何 enabled 引擎具备该 tag → 新建场景 ERROR（400）、存量场景 WARN。

## 现象与证据（生产实测 2026-11-26 00:16–03:10 CST）

- `agent_tasks` 中 6 个 `agent_type=sre`、`pool_tag=sre` 任务创建后从未被认领（`runtime_id=0`、`started_at=NULL`），滞留 1h35m–2h53m；
- 全库 215 个 `healthy=1 AND status='online'` 引擎，但带 `sre` 能力的仅 1 个，且 `scope=repo owner_id=gitcode:hwScilab/sci-space`——不覆盖 `Lingxi-HandsOn/gallery`，无 `scope=global` 引擎；
- 该窗口 `grape-worker`/`grape-mgmt` 日志中**零**与该批派发相关的 ERROR/WARNING：`claim_by_tag()` 候选为空时静默 `return None`；
- `_sweep_no_progress_tasks` / cleanup 的 900s/600s 口径只扫 `status='running'`，`runtime_id=0` 排队任务无超时、无龄期告警。

## 范围

### In Scope

- `src/domains/runtime/engine/queue_starve.py`（新增）：候选探测 + 派发闸门 + 龄期扫描；
- `enqueue_task`：入队后结构性空候选闸门；`cleanup`：龄期扫描接入既有 reap 周期；
- observability：`grape_task_queue_starved_total{pool_tag,repo_key}` 计数出口；
- `scenes.py`：场景保存期角色能力存在性校验（新建 400 / 存量 WARN）；
- 单测覆盖结构性空、瞬态不误杀、软阈值只告警一次、硬阈值 cancelled、场景校验分级。

### Out of Scope

- 生产环境补齐 `sre` 引擎能力 / 修正 `owner_id/scope` 配置（运维配置，另单执行）；
- 管理台看板与告警阈值 UI；
- 历史已滞留任务的数据修复（运维按诊断 SQL 清理）；
- 新增数据库列（本单用既有 `result_text` / `errors` 承载结构化诊断，不做 DDL）。

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 空集处理时机 | 立即失败 / 等待龄期 | 结构性空立即失败，瞬态空走龄期 | 兼顾快速暴露与避免误杀晚注册引擎 |
| 软/硬阈值 | 同值 30min / 软 30min + 硬 60min | 软 1800s / 硬 3600s（env 可调） | 原文两值同值无法形成两条可验证路径 |
| 「只告警一次」持久化 | 内存 / 新增列 / 既有列 | 既有 `agent_tasks.errors` 文本标记 | 周期进程多副本 + 重启后仍需去重；避免 DDL 迁移面 |
| 注册表冷启动 | 判结构性空 / 视为瞬态 | 视为瞬态（跳过闸门） | 空集群/新环境首批任务不应被判死 |
| 场景校验分级 | 一律 400 / 分级 | 新建 400，存量 WARN | 不阻断存量场景的日常修订 |

## 验收标准

- [ ] 单测：候选为结构性空集（无 tag 能力 / 有 tag 但无 scope 覆盖）→ 任务落 `failed`，`result_text` 含 `repo_key/pool_tag/candidate_count/waited_seconds/reason_code`；
- [ ] 单测：有可覆盖引擎但离线/满载 → **不**立即失败，进入龄期监控；
- [ ] 单测：`queued` 超软阈值多次扫描只产生一条 WARN，`grape_task_queue_starved_total` 仅 +1（重启后不重复）；
- [ ] 单测：软阈值只告警不取消；硬阈值自动 `cancelled` 并落可追溯原因；
- [ ] 单测：场景声明 `sre` 节点但无具备该 tag 的引擎 → 新建 400 / 存量 WARN 且不阻断；
- [ ] 生产回归：`SELECT COUNT(*) FROM agent_tasks WHERE status='queued' AND created_at < UTC_TIMESTAMP()-INTERVAL 1 HOUR` 恒为 0（或每条都有诊断）。

## 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 立即失败误杀晚注册引擎 | High | 仅结构性空才立即失败；注册表 0 行时跳过闸门；瞬态交龄期 |
| 龄期扫描与既有 reap 抢锁 | Med | 复用 `cleanup._sweep_cursor()`（own-DSN / 主库两态），批量短事务 |
| 场景校验阻断存量配置 | Med | 新建 400 / 存量 WARN 分级；无引擎时跳过 |
| 指标出口缺失 | Low | 埋点异常全部吞掉，日志兜底 |