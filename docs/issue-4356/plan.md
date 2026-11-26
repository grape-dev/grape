# Issue #4356（合并 #4354）实施记录：issue.stage 空值回填 + 入口补默认值 + 出口告警去重

> 需求与验收口径见 Issue #4356 的 Spec 评论（id 203700684）。本文件记录实施落点、
> 关键决策与可复现证据，供审查对账。

## 1. 根因（三处，同一现象）

| # | 位置 | 缺陷 |
|---|---|---|
| 1 | `src/domains/runtime/migrations`（缺失） | `issue.stage` 在存量库可为 NULL/`''`，从来没有一条**登记式**回填迁移收敛；legacy 补列 `TEXT DEFAULT 'vod'` 只对**新行**生效 |
| 2 | `issues_center._ensure_assignee_task_card` / `issues_center.ensure_issue_task` / `routes/tasks.ensure_issue_task` / `runtime.public.ensure_issue_card` 的建档 INSERT | 列清单不含 `stage` → 落库即 NULL（该列在存量库无 DB 默认值），持续再生脏行 |
| 3 | `issues_center._query_tasks` 出口归一分支 | 逐行 `log.warning`、无去重：14~15 行脏行 × 每小时列表请求数 = 174~244 条/小时同文案 WARN（4 台主控合计），把真实告警淹没 |

归一行为本身（`_stage = "vod"`，Issue #2111）是正确口径，本次**不改**，只降噪 + 消因。

## 2. 改动

1. **回填迁移 202611250010**（`kind="backfill"`, `domains=("runtime",)`, 带 `post_check`）
   - SQL 住属主域 `src/domains/runtime/migrations/issue_stage_backfill.py`；
     `src/api/db_setup.py` 只做 `register_migration` 接线（P0-2：写在 db_setup 会新增
     api→runtime 跨域直查，`scripts/foreign_table_refs.py --check` 棘轮必红）。
   - `WHERE stage IS NULL OR TRIM(stage) = ''`，分批 ≤500 行/批，回填后不再命中 → 幂等；
     UPDATE 再带一遍同一条件（不覆盖并发写入的真实阶段）。
   - 回填值：默认 `vod`；`events` 该单最新 `agent_type` 属于
     `{vod, issue, coding, qa, sre, done}` 时按真实阶段回填，其余（未知 agent、合成卡 #0）一律 `vod`。
   - 缺列时先 `_ensure_column("issue", "stage", "TEXT DEFAULT 'vod'", allow_copy=True)`（极老库兜底）。
   - 异常一律抛出（不吞）→ 不盖章、下次启动重试；`post_check` 断言脏行计数 = 0 才盖章。
2. **出口告警去重**：`_warn_stage_empty_once(repo_key, issue_number)`，进程内按复合键
   首见 WARNING、复现 DEBUG，容量上限 2048（超限清空重建）。`/mine`、repo 列表、COUNT
   富化共用 `_query_tasks` 同一出口循环，一处修复覆盖全部出口。
3. **建档 INSERT 补 `stage='vod'`**：Spec 的三条（`_ensure_assignee_task_card`、
   `ensure_issue_task`(issues_center)、`ensure_issue_task`(routes/tasks)）之外，实施时机械
   盘点发现同类兄弟路径 `runtime.public.ensure_issue_card`（`issue_card_ensure_insert_plain`
   最小建档行，`session_store._sync_issue_fields(ensure_row=True)` 会走到），同样不写
   `stage` → 一并补齐（**修类不修点**；不加则新脏行仍会再生）。
4. 测试（按改动分层，便于逐个 commit 对账）：
   - `tests/runtime/test_issue_4356_issue_stage_backfill.py`：登记契约 / 回填 scope / events
     推断 / 幂等 / 分批 / post_check（10 例）；
   - `tests/runtime/test_issue_4356_issue_card_stage.py`：三条建档 INSERT + `ensure_issue_card`
     兄弟路径落库值断言（4 例）；
   - `tests/runtime/test_issue_4356_stage_empty_exit.py`：去重函数（首见 WARN / 复现 DEBUG /
     复合键粒度 / 2048 上限）+ 调用点守卫（4 例）；
   - `tests/runtime/test_issue_4356_mine_stage_warn_dedup.py`：走真实 `_query_tasks` 出口的
     端到端降噪（3 例）。

## 3. 与 #4354 的关系（口径差异，审查请确认）

#4354 的 Spec 另提「合成 ident 分流（`is_synthetic`/`synthetic_kind`）、合成卡 stage 写
`synthetic/pr`、前端隐藏 `#0`」。#4356 的 Spec 明确把这些排除在范围外，并规定三条 INSERT
统一写 `'vod'`（"归一逻辑与 vod 兜底保持不变"）。本 PR 按 **#4356 Spec** 实施：

- 已消除 #4354 的全部**缺陷后果**：脏行归零、`issue_number=0` 合成卡不再产生 WARN、建档不再落 NULL；
- 未做 #4354 的**展示层重构**（前端卡片、`synthetic` 阶段语义）——如需该口径，建议另开单，
  避免与本 PR 的「归一不变」验收冲突。

## 4. 证据（本地隔离库全链路，非生产数据）

隔离 sqlite 库上模拟「其它迁移全盖章、仅 202611250010 pending」的升级瞬间，插入 15 行
stage 空值 + 5 行非空 stage 对照，然后走**真实迁移执行器** `db_setup._run_migrations_with_conn(db)`：

```
[before] dirty_rows=15 stamp=None
[after ] dirty_rows=0  stamp=('202611250010', 'issue-stage-empty-backfill', 'backfill')

issue_number | before | after  | 期望
           0 | None   |  vod   | vod      (assignee/PR 订阅合成卡)
         379 | None   |  coding| coding   (events 最新 agent_type=coding)
         380 | ''     |  qa    | qa       (events 最新 agent_type=qa)
        3625 | '   '  |  vod   | vod
        4001 | None   |  vod   | vod      (events 只有白名单外 agent_type，不采用)
        4002..4011 | NULL/''/空白 | vod | vod
        5001 |  qa    |  qa    | qa       ← 非空 stage 未被改动
        5002 |  done  |  done  | done     ←
        5003 |  coding| coding | coding   ←
        5004 |  sre   |  sre   | sre      ←
        5005 |  issue | issue  | issue    ←

[rerun ] dirty_rows=0（版本已盖章 → 0 pending，无二次写入）
[post_check 反例] 抛错（预期）: 202611250010 post_check 未收敛：issue.stage 空值仍有 1 行
```

> 真实生产库的 15 行 before/after 抽样需在目标环境执行
> `SELECT id, repo_key, issue_number, stage FROM issue WHERE stage IS NULL OR TRIM(stage)=''`
> 与升级后同表复查——本地库无生产数据，此处给出的是可复现的等价模拟。

## 5. 验证命令与结果

```
python3 -m pytest tests/api/test_migration_track_guard.py tests/mgmt/test_org_backfill_migrations.py \
  tests/arch/test_foreign_table_refs.py tests/runtime/test_issue_4356_*.py  → 37 passed / 3 failed
python3 -m pytest tests/test_issue_2111_mine_stage_unified.py tests/runtime/test_issue_805_creator.py \
  tests/runtime/test_task_center_ensure.py tests/api/test_issue_2072_issue_number_int.py
  → 20 passed / 11 failed，与基线 origin/arch-weekly-11-ljt（96f6589d）**完全同集**
make lint         → OK（duplicate-defs 0 / F811 未新增 / async-blocking 未新增）
python3 scripts/check-arch.py                     → RESULT: PASS
python3 scripts/foreign_table_refs.py --owner-json configs/table_ownership.json --check
  → FAIL：新增跨域引用 meta←mgmt 1 处（1677 引用 / 67 跨域 / 26 对，与基线逐字相同）
```

3 项失败均在**裸基线 worktree（origin/arch-weekly-11-ljt @ 96f6589d）逐条复现**，非本 PR 引入：

- `test_registered_versions_unique` / `..._at_runtime`：当时基线自身 `202611250014` 撞号
  （`issue4366-event-agent-logs-append-only` vs `issue4445-tmp-janitor-metrics-columns`）；
  该撞号已由 #4366 改号 `202611250016` 消除（PR #2332 QA 复审 Critical）。与本条
  `202611250010` 无关。
- `tests/arch/test_foreign_table_refs.py`：基线新增 `meta←mgmt` 1 处未入 allowlist。

## 6. 变基记录（2026-11-26）

基于基线 `923c1393` → `96f6589d`（`origin/arch-weekly-11-ljt` 尖端，含 #4328 对
`src/domains/runtime/routes/tasks.py` 的 ident 修复）变基，7 个提交逐字重放（末次基线在同一文件尾新增 #3819 登记块，其后 #3819 已随 PR #2332 改号 `202611260004`，按「基线块 + 本条块」双保留解决，两条 `register_migration` 各自独立）：

- `routes/tasks.py:84` / `:373` 恢复基线 `issue_number: str | int` 口径，`:385` 基线注释
  「Issue #4328：ident 已是平台原生 str|int，禁止再 int() 强转」保留；本 PR 只改
  `:194` 建档 INSERT 的 `stage` 列，两处改动互不覆盖。
- `src/api/db_setup.py` 登记块仍在文件尾，版本号 `202611250010` 与基线已用号
  （001–009、012–015）无交集。

## 7. 风险与回滚

| 风险 | 处置 |
|---|---|
| 迁移版本号撞号 → 被判「已执行」永久跳过 | 取未占用的 `202611250010`（合入基线 `96f6589d` 后该日号段已用到 `202611250015`，010/011 仍空；原 `202611250007` 被基线 autopilot 迁移占用故改号）；#4366 的 `202611250014` 与 #4445 撞号已在 PR #2332 复审后改号 `202611250016`（与本条无关）；`test_registered_versions_unique_at_runtime` 运行时唯一性守卫覆盖 |
| 回填覆盖并发写入的真实阶段 | UPDATE 自带 `stage IS NULL OR TRIM(stage)=''` 条件（双保险） |
| events 推断出错误阶段 | 白名单 `{vod,issue,coding,qa,sre,done}` 之外一律 `vod`；推断只看同 `repo_key` 同单号最新 seq（有跨仓隔离用例） |
| 回填失败却盖章 | 异常不吞 + `post_check` 脏行=0 才盖章；不收敛 → 不盖章、下次启动重试 |
| 告警被彻底静音、真实异常看不见 | 复现降 `debug` 而非丢弃；新 key 首见仍 WARN；容量上限只清历史 key |

回滚：删除 `db_setup.py` 的 202611250010 登记块即可（迁移已盖章的库不会回滚数据，
回填值均为合法阶段），代码侧 revert 三次建档 INSERT 的 `stage` 列即可。