# 组织需求下派（Org Dispatch）优化方案

> 状态：草案，供评审。本文只讨论**现有需求下派逻辑的优化**，不改“场景用途/用户自建场景区分”的设计。
> 代码基线：`dev`（含 #3142 的自动交办修复）。引用位置以当前代码为准。

## 0. 结论摘要

| 优先级 | 问题 | 优化 | 预期收益 |
|---|---|---|---|
| P0 | 收口判定受 SRE 时序影响 | 改为「QA 过即收口，SRE 非阻塞」，不再看最新 task_status | 消除父需求被 SRE 失败拖成 failed 的竞态 |
| P0 | 单次 sweep 持 `db_lock` 做跨域查询 + N+1 | 锁内只读快照，锁外判定，条件更新 | 大幅缩短锁持有时间，避免阻塞下派写 |
| P0 | 子 Issue 逐个串行创建 | 有界并发 + 批量场景解析 + token 复用 | 20 目标从约 N×1.5s 降到约 N/并发×1.5s |
| P0 | 子任务 SRE 被 A2A 入口短路（根本不跑） | 解耦“预检容忍 SRE”与“执行跳过 SRE”：预检容忍、执行照跑、父收口不等 | SRE 正常执行，成败不影响父需求 |
| P1 | 建单失败只能人工 retry，创建中断靠 2h 超时 | 自动重试 + 创建态恢复 | 瞬时 VCS/网络失败自愈 |
| P1 | sweep 查询缺状态索引 | 补 `(status)` / `(dispatch_id,status)` 索引 | 积压时 sweep 不退化 |
| P1 | 失败原因/进度不可见 | 扩展 detail 字段 + 前端展示 | 定位快，减少“系统卡住”体感 |
| P2 | 观测指标缺失 | 创建/推进/收口耗时与重试指标 | 容量与 SLA 可量化 |

---

## 1. 现状链路

```
POST /api/orgs/{org_id}/dispatches
  └─ create_dispatch()                       org_dispatch.py:1065
       1. 校验目标数 / 父 Issue / 活动批次
       2. 幂等键 + 插入 dispatch + N 条 target（status=pending）
       3. build_org_snapshot()（组织上下文快照）
       4. for target in targets:            ← 串行
            await _create_child_issue()      org_dispatch.py:794
              - _resolve_target_scene_detail()  （每次新建 precheck cache）
              - _repo_bot_token()
              - runtime_public.create_task_via_issue()（VCS 建单）
              - 写 target=creating/running、child_issue_number
       5. _aggregate_dispatch() / 评论入队 / 返回 detail

周期 sweeper（默认 60s）                     org_dispatch.py:1961
  └─ 对每个非终态 dispatch：
       _refresh_targets_from_issues()          持 db_lock 做跨域读 + 每 target N 次查询
       _timeout_targets()
       _aggregate_dispatch()
       _enqueue_terminal_comments()
       _maybe_trigger_terminal_aggregate()     全部 target 终态 → 触发 qa 聚合
```

---

## 2. 问题清单与证据

### P0-1 收口判定仍受 SRE 结果影响

`_terminal_status_for()`（`org_dispatch.py:178`）当前：

```python
if (sre_skipped and issue_status == "pending_review"
        and task_status not in ("failed", "timeout_failed", "cancelled")):
    return "completed", ""
```

问题：
- 命中条件依赖**最新 task_status**。若第一次 sweep 前 SRE 已失败，`task_status=failed` 不命中，target 被拖到 `failed/needs_review`，父需求失败；
- 与产品目标「子需求 QA 收口、SRE 成功/失败不影响父需求」不一致；
- 收口结果取决于 sweep 时序，不确定。

### P0-2 sweep 锁内做跨域调用与 N+1 查询

`_refresh_targets_from_issues()`（`org_dispatch.py:1418`）在 `with db_lock:` 内：
- 对每个 target 调 `runtime_public.issue_brief()`（跨域 + DB 读）；
- 每个 target 再查 `_latest_task_status` / `_pr_evidence` / `_latest_failed_a2a` / `_target_has_inflight`。

影响：
- 单次 sweep 锁持有时间随 target 数线性增长；
- 与下派创建、cancel/retry、评论 outbox 争同一把锁；
- 积压时（`SWEEP_BATCH_LIMIT=200`）表现为下派接口偶发卡顿、收口延迟。

### P0-3 子 Issue 串行创建

`create_dispatch()` 的 `for target in target_rows:`（`org_dispatch.py:1249`）逐个 `await _create_child_issue()`：

- 每个目标包含：场景解析 + precheck（`get_pipeline_config(use_cache=False)`）、bot token 查询、VCS 建单；
- 20 个目标即 20 次串行远端调用，接口同步等待，用户侧体感“下派很久”；
- 任一目标慢/限流会拖住整批。

### P1-1 创建失败/中断的恢复不足

- `_create_child_issue` 抛错 → `_mark_target_failed`，之后只能人工 `retry_target`；
- 进程在创建中途重启：target 停在 `pending/creating`，要等 `ORG_DISPATCH_TARGET_TIMEOUT`（默认 7200s）才收口；
- 瞬时错误（VCS 429/5xx、网络超时）没有自动重试。

### P1-2 sweep 查询缺状态索引

`db_setup.py` 已有 `dispatch(org)`、`target(dispatch_id)`、outbox(status)，但 sweep 入口查询是：

```sql
... FROM grape_t_org_dispatch WHERE status IN ('dispatching','running','aggregating')
UNION
... FROM grape_t_org_dispatch_target WHERE status IN ('pending','creating','running','needs_review')
```

缺 `dispatch(status)` 与 `target(status)` 索引，积压时退化为扫描。

### P1-3 失败原因与进度不可见

- detail 只有 target status/error，缺少：
  - 当前阶段（创建/执行/收口）
  - 错误码（`BOT_TOKEN_MISSING` / `NO_TARGET_SCENE` / `CREATE_FAILED` / `timeout`）
  - 重试次数、下次重试时间
- 前端在 dispatch 创建期间没有逐步进度，长任务看起来“卡住”。

### P1-4 场景解析与 token 重复计算

- `_resolve_target_scene_detail()` 每次调用内部新建 `precheck_cache`，同一批次的多个 target 无法共享；
- `_scene_ends_with_sre()` 又用 `use_cache=False` 读一次配置；
- `_repo_bot_token()` 每个 target 重复查。

### P2-1 观测指标不足

已有 `org_metrics.observe_dispatch` 与 inflight，但缺少：
- 创建阶段耗时（按 target 数、成功/部分失败）
- sweep 单轮耗时、锁等待
- 目标创建→终态收口时延
- 自动重试次数与成功率

### P2-2 收口/重放语义可再收紧

- `sre_skipped` 是 target 级历史字段，语义与新的收口目标重叠；
- 收口记录、聚合 outbox、target 评论三套幂等键之间缺少统一的“批次 revision”解释文档。

---

## 3. 优化方案

### P0-1 收口语义：QA 过即完成，SRE 非阻塞

**改动**：`org_dispatch._terminal_status_for()`：

```python
if sre_skipped:
    if issue_status == "completed" or stage == "done":
        return "completed", ""
    if issue_status == "pending_review" or stage in ("sre", "deploy"):
        # QA 已过：SRE 在跑/成功/失败都不再影响父需求
        return "completed", ""
```

保留：
- QA 自己在 `stage=qa` 失败 → 不命中，仍走 failed/needs_review；
- `pending_review` 人类待审 → 父需求按完成收口（与现状一致）。

**测试**：
- QA 过 + SRE failed（task_status=failed、stage=sre）→ target completed；
- QA 过 + SRE running（stage=sre）→ completed；
- QA 失败（stage=qa、status=failed）→ 不收口；
- 原 `test_org_flow_closure` 全量回归。

**风险**：低。只改纯函数判定，不改执行与派发。

---

### P0-2 sweep 锁粒度与批量读

**改动**：
1. `_refresh_targets_from_issues` 拆成 3 步：
   - 锁内：只取 target 快照（repo_key / child_issue_number / done_when / status / revision）；
   - 锁外：逐 target 读 issue/task/PR 证据，计算目标状态；
   - 锁内：`UPDATE ... WHERE id=? AND revision=? AND status IN (...)` 条件落库。
2. 批量读取：
   - 按 dispatch 收集 `(repo_key, issue_number)`，优先批量 `issue_brief_many`；
   - `_latest_task_status` 改为一次 `IN` 查询或按 dispatch 缓存；
   - 同一 sweep 轮内缓存 `issue_brief`，避免 refresh/aggregate 重复查。
3. 同一轮 sweep 内只对**状态可能变化**的 target 做读取：`revision`/`finished_at` 未变且非 in-flight 的跳过。

**预期**：锁持有时间从“O(targets × 跨域读)”降到“O(1) 取快照 + O(targets) 短更新”，200 批次积压时下派接口不被 sweeper 阻塞。

**风险**：中。需要保证并发 cancel/retry 下条件更新不覆盖；用 revision 条件更新，冲突下轮重试。

---

### P0-3 子 Issue 有界并发创建

**改动**：
1. `create_dispatch` 预解析阶段：
   - 整批共享一个 `precheck_cache`；
   - `_resolve_target_scene_detail(..., cache=...)` 增加 cache 参数；
   - 场景解析用 `asyncio.gather` 并发（纯读，无副作用）。
2. 建单阶段：

```python
sem = asyncio.Semaphore(ORG_DISPATCH_CREATE_CONCURRENCY)  # 默认 4，env 可调

async def _one(t):
    async with sem:
        try:
            return await _create_child_issue(...)
        except Exception as exc:
            _mark_target_failed(...)
            return None

await asyncio.gather(*[_one(t) for t in target_rows])
```

3. 保持每个 target 的失败隔离；创建完成后统一 `_aggregate_dispatch()`。
4. bot token 按 repo 缓存（dispatch 内一次）。

**预期**：
- N=20、单目标 1.5s、并发 4 → 约 7.5s（原约 30s）；
- 限流场景由并发度上限保护，避免打爆 VCS。

**风险**：
- VCS 客户端线程安全/限流：`_create_child_issue` 内部对同步 VCS 调用已 `asyncio.to_thread`，并发受信号量约束；
- DB 写仍受 `db_lock` 串行，但网络部分可重叠；
- 需要压测确认目标仓库限流阈值，并发度默认 4 可下调。

---

### P0-4 解耦「预检容忍 SRE」与「执行跳过 SRE」

**现状**（评估发现的缺口）：
- 建子 Issue 时写 `issue.skip_terminal_sre=1`（`org_dispatch.py:892`），并把同名字段传给建单；
- 共享 A2A 派发入口 `src/api/a2a_dispatch.py:512` 对 `agent_name=="sre"` 且该标记为真的 issue **直接 confirm done + event skipped**；
- 因此组织下派的子任务 SRE **不会执行**，不是“执行了但不影响父收口”。

**目标**：子场景/子流水线的 SRE 照常执行；父需求在 QA 收口，SRE 成功/失败都不回写父 target。

**改动**：
1. `CreateIssueBody` 增加内部字段 `precheck_skip_terminal_sre`（默认 False，仅内部身份可用）；
2. 建单预检使用 `skip_terminal_sre or precheck_skip_terminal_sre`（只放宽预检，不写执行跳过标记）；
3. 组织下派建子 Issue 改为：
   ```python
   "skip_terminal_sre": False,
   "precheck_skip_terminal_sre": bool(sre_skipped),
   ```
   并删除 `set_issue_skip_terminal_sre(..., True)` 的写入；
4. `a2a_dispatch` 的 SRE 短路只对显式 `skip_terminal_sre=1` 的 issue 生效——普通场景/其它功能不受影响；
5. target 行保留 `sre_skipped=1`，仅用于父收口判定（`P0-1`）。

**测试**：
- 组织下派子 Issue：SRE 节点正常派发/执行，不返回 `terminal_sre_skipped`；
- SRE 成功/失败后父 target 均 completed（QA 已过）；
- 普通 Issue（未标记）：SRE 派发行为与基线逐字节一致；
- 显式 `skip_terminal_sre=True` 的既有内部调用仍保持短路。

**风险**：中高——触及共享 A2A 入口，但完全由 issue 标记收窄；必须补普通 SRE 回归。

### P1-1 自动重试与创建态恢复

**改动**：
1. 新列（`grape_t_org_dispatch_target`）：
   - `create_attempts INTEGER DEFAULT 0`
   - `next_retry_at TEXT`
   - `error_code TEXT`
2. 对**可重试错误**（网络超时、VCS 429/5xx、`CREATE_FAILED` 非 4xx 业务错）：
   - `status='pending'`，`create_attempts+=1`，`next_retry_at = now + backoff(attempts)`；
   - backoff：30s → 2min → 10min，最多 3 次（env 可调）。
3. sweep 每轮对 `status IN ('pending','creating') AND create_attempts < max AND next_retry_at<=now` 重新调用 `_create_child_issue`；
   - 建单侧有同名 title 查重，天然幂等；
   - 重试成功后转 running。
4. 不可重试错误（`NO_TARGET_SCENE`、`BOT_TOKEN_MISSING`、无权限）直接 failed，error_code 明确。

**预期**：瞬时失败不再要求人工 retry；重启后 pending 目标自动恢复，不再等 2h 超时。

**风险**：中。需要明确可重试分类，避免对 4xx 业务错误反复打 VCS。

---

### P1-2 索引

新增（`db_setup.py`）：

```sql
CREATE INDEX IF NOT EXISTS idx_org_dispatch_status
  ON grape_t_org_dispatch(status);
CREATE INDEX IF NOT EXISTS idx_org_dispatch_target_status
  ON grape_t_org_dispatch_target(status);
```

上线前用 `EXPLAIN` 验证 sweep 两条查询均命中索引；低峰期执行（表大时在线 DDL 需评估）。

---

### P1-3 进度与错误可见

**改动**：
1. `_target_payload()` 增加：
   - `phase`：`creating` / `running` / `closure_pending` / terminal
   - `error_code`
   - `create_attempts` / `next_retry_at`
   - `last_checked_at`
2. `GET /orgs/{id}/dispatches/{id}` 返回 `progress: {total, created, running, terminal, failed}`。
3. 前端下派后轮询 detail（1-2s），展示“已创建 x/y、失败原因、重试中”；创建接口返回后即可进入该视图。
4. 失败 target 行提供“重试”按钮（复用 `retry_target`）。

**风险**：低（只增字段）。

---

### P1-4 场景/token 复用

- `_resolve_target_scene_detail` 增加可选 `precheck_cache` 参数，dispatch 内共享；
- `_scene_ends_with_sre` 读取改为接受已解析 nodes，或同一 dispatch 内缓存；
- `_repo_bot_token` 在 dispatch 内按 repo 缓存，创建重试复用。

**风险**：低；注意缓存 key 必须含 repo_key + scene_id + skip_terminal_sre（现有 precheck 已如此）。

---

### P2-1 指标与日志

新增：
- `org_dispatch_create_seconds{targets_bucket,result}`
- `org_dispatch_sweep_seconds{batch_size}`
- `org_dispatch_target_retry_total{reason}`
- `org_dispatch_closure_latency_seconds`（全部 target 终态 → dispatch 终态）
- 日志统一带 `dispatch_id`、`target repo_key`、`phase`、`attempt`。

**风险**：低。

---

### P2-2 收口语义收尾

- 新批次不再写 `sre_skipped`（改由 join policy，见后续独立方案）；
- 历史行保留读兼容；
- 收口记录/outbox 幂等键写入文档，避免后续重复踩坑。

---

## 4. 分阶段落地

| 阶段 | 内容 | 可独立上线 | 预计改动量 |
|---|---|---|---|
| 1 | P0-1 收口判定 + 测试 | 是 | 1 函数 + 4 用例 |
| 2 | P0-2 sweep 锁粒度 + 批量读 | 是 | 1-2 函数重构 |
| 3 | P0-3 并发创建 + 场景缓存 | 是 | create_dispatch + helper |
| 3.5 | P0-4 SRE 预检/执行解耦 | 是（需建单字段） | create 路由 + org dispatch + a2a 回归 |
| 4 | P1-1 自动重试（迁移 + sweep 分支） | 是（需迁移） | 迁移 + 2 函数 |
| 5 | P1-2 索引 | 是 | DDL |
| 6 | P1-3 detail/进度 + 前端 | 是 | API + 前端 |
| 7 | P2-1 指标 | 是 | 埋点 |

建议先做 1+2（正确性与稳定性），再做 3（体感），4-7 按迭代排。

---

## 5. 验收指标

| 指标 | 现状（估计/待基准） | 目标 |
|---|---|---|
| 20 目标下派接口 P95 | ~30s（串行 × 1.5s） | ≤ 10s（并发 4） |
| sweep 单轮锁持有 | 随 target 数线性增长 | ≤ 100ms/批次 |
| 200 批次积压下派接口 P95 | 偶发被 sweep 阻塞 | 无明显阻塞（< 1s 抖动） |
| 瞬时 VCS 失败自愈率 | 0（需人工） | ≥ 80%（3 次重试内） |
| QA 过 + SRE 失败父收口 | 依赖 sweep 时序 | 100% completed |
| 创建中断恢复 | 等 2h 超时 | 下一轮 sweep（≤ 60s）自动恢复或明确失败 |

> 上述现状数值是静态估算；落地前先在预发用 5/20 目标各跑 10 次取基线。

---

## 6. 测试计划

- 单元：
  - `_terminal_status_for` 矩阵（QA 过/SRE 失败、QA 失败、running、pending_review、sre_skipped False）；
  - 场景解析缓存命中；
  - 重试分类与 backoff。
- 集成（`tests/integration`）：
  - 5/20 目标下派：全部子 Issue 创建成功，target 进入 running；
  - 子 Issue QA 收口后父批次 completed（不依赖 SRE）；
  - 子 Issue QA 失败父批次 failed/needs_review；
  - 创建中途异常：自动重试成功；超过次数明确 failed；
  - 并发 cancel/retry 与 sweep 竞争：状态不覆盖、revision 单调。
- 性能：
  - sweep 200 批次锁等待与耗时；
  - 20 目标创建 P95。
- 回归：`test_org_flow_closure`、`test_org_dispatch`、`test_org_demand_pause_before_qa` 全量绿。

---

## 7. 待决策

1. 并发创建默认值：4 还是 6？（取决于目标仓库 VCS 限流）
2. 自动重试上限与 backoff：3 次够不够？是否引入 outbox 统一重试？
3. 创建接口是否保留同步：并发后 20 目标约 7.5s，是否还需要 202 + 后台创建？
4. `sre_skipped` 何时彻底退役：阶段 1 后是否立即停止写新批次？
5. 是否把 P1-3 的进度视图并入本次 PR，还是单独前端迭代。
---

## 8. 已实现的 LoopForge 式收口（2026-12-08）

### 8.1 核心变化

- target 增加 `attempt_no / attempt_started_seq / outcome / failure_class / evidence_json / retry_count / last_progress_at`；
- dispatch 增加 `join_policy`（默认 `qa_all_success`）；
- 收口不再只看 issue 当前 status/stage，而是结合最新 task、PR 事件、attempt 序号与超时证据；
- 瞬时 A2A 失败记 `failed_retryable/transient`，不再永久 partial_failed：批次保持 running，后续成功可覆盖；
- 瞬时失败后既无新失败事件又越过超时 → 转 `needs_review`（`failure_class=retry_exhausted`），不再把批次永久卡在 running；
- 超时有 PR 证据 → `needs_review`（不判失败）；无证据 → failed + `failure_class=timeout`，可人工 retry；
- QA 真正 completed 才按 `qa_passed` 收口；SRE 仍执行但不阻塞；
- 目标级状态迁移（收口/重开）写 `target_transition` 审计，detail 含 from/to、outcome、failure_class 与证据摘要，批次 running 期间也可追溯判态依据；
- `update_task_status` 补偿路径不在此模块内，未改全局行为（避免影响非组织场景）。

### 8.2 Join Policy

| policy | 批次完成条件 |
|---|---|
| `qa_all_success`（默认） | 所有 target `completed` |
| `all_success` | `qa_all_success` 的别名；完成条件相同，target 的 done_when 决定单目标口径 |
| `none_failed_min_one_success` | 至少一个 completed 且无终态 failed |
| `all_terminal` | 所有 target 终态即收口；全 failed/cancelled → failed，部分失败 → partial_failed，其余 → needs_review |

### 8.3 真实数据回归

旧批次 `c43b0a0f...` 重新 sweep 后：

- GTD-Backend：`timeout` + 有 PR #6 → `needs_review`（不再是 partial_failed/failed）；
- GTD-Portal：QA completed → `completed`；
- dispatch：`needs_review`（一条完成、一条待人工），不再误导为整批失败。

### 8.4 测试

- `tests/mgmt/test_org_dispatch.py` 63 项通过；
- 组织闭环 integration 13 项通过；
- 新增：transient A2A 恢复、超时有 PR 转 needs_review、瞬时失败超时转 retry_exhausted、completed+transient 批次保持 running、retry attempt 递增、`all_terminal` 三分支、join policy 部分成功、目标级状态迁移审计。
