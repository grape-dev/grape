# Plan: Issue #6719 — 显式池广播关闭的认领、归因、回收、派发统一口径

## 1. 认领侧（service.py）

- `claim()`：广播关闭时池分支条件由
  `runtime_id=0 AND pool_agent_type!='' AND pool_explicit=1 AND pool_engine_ids!=''`
  改为 `runtime_id=0 AND pool_agent_type!='' AND COALESCE(pool_engine_ids,'') NOT IN ('', '[]')`。
  后续 `pool_engine_ids` 成员校验保留，空集合（`''` / `'[]'`）仍不认领。
- `_claim_by_tag_plan()`：`explicit_only = not broadcast_enabled`，候选额外条件只保留
  `COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]')`；移除 `pool_explicit` 列依赖。
- `claim_by_tag()`：候选枚举已按集合非空收窄，移除依赖 `pool_explicit` 列的提前返回。
- `local_claimer` / 远端 worker 轮询复用 `claim` / `claim_by_tag`，无需单独改 SQL。

## 2. 归因侧（service.py）

- `_classify_unclaimed_reason()`：`_broadcast_off` 非空时先判容量——任一广播关闭引擎有
  空闲槽 → `broadcast_disabled`；全部满载 → `all_busy`。
- `_fail_task_pool_unclaimed()`：显式池 `broadcast_disabled` 文案改为「指定引擎集合内引擎
  均已关闭广播（broadcast_enabled=0），集合仍可被这些引擎认领但未被认领」，并追加
  「打开广播、改绑参与广播引擎或确认 claimer」指引；`failure_info.error_code` 记录桶名
  （`reason_code` 非 `finalize_failure_info` 保留字段），并带 `suggested_action` / `engines`。
- `_check_stale_queued_tasks()`：`_directed` 只保留 `runtime_id>0` / `source=directed`；
  非定向且非 auto 的池任务（`pool_engine_ids` 非空）视为显式语境，与认领准入同判据，
  归因使用 `require_broadcast=True`。可达性判定对显式语境忽略广播维度，避免把可被
  集合内引擎认领的任务提前判不可达。`source=auto` 可释放到全局池，保持广播语义的
  可达性判定以触发降级。广播关闭且满载（`all_busy`）按容量问题收口：`source=auto`
  先降级全局池，其余复用 #5470 一次容量宽限，宽限用尽判死，不再无条件排队。

## 3. 回收侧（queue_starve.py / service.py）

- `CandidateProbe` 常量：统一值 `broadcast_disabled`（单一名称 `REASON_BROADCAST_DISABLED`）。
- `probe_claim_candidates()`：新增可选 `engine_ids`，显式池只探测集合成员；广播关闭
  候选先判容量——任一有空槽归 `broadcast_disabled`，全部满载归 `all_busy`；广播开启
  覆盖引擎全部满载同样归 `all_busy`，与 900s 分类器同口径。
- `sweep_queue_starved_once()`：读取 `pool_engine_ids`，显式池按集合成员探测；超时收敛时
  `error_code` 使用探针 reason_code（`broadcast_disabled` / `all_busy`，否则
  `queue_wait_timeout`）。
- `_check_stale_queued_tasks()`：归因与判死统一走 `_classify_unclaimed_reason`（广播 +
  容量同一把尺），不再叠加一条与分类器重复的探针补位路径。
- 入队闸门已有 probe 调用，对显式池同样传入 `engine_ids`，保持同源。

## 4. 派发侧（engine_select.py）

- `_engines_by_ids` / `_engines_by_uids` SELECT 增列 `broadcast_enabled`；旧 schema 缺列时
  回退旧列集并把 `broadcast_enabled` 置 1（fail-open）。
- `get_scene_pool_engine_ids()` 构建健康集合时排除 `broadcast_enabled=0`；若健康成员
  只余广播关闭引擎，返回单元素 JSON 集合（任务级定向），不再返回 `None` 全灭。

## 5. 测试

- 新增 `tests/runtime/test_issue_6719_explicit_pool_broadcast.py`：
  认领放行（claim / claim_by_tag，含 `pool_explicit=0` 非空集合）、空集合不认领、
  归因桶 `broadcast_disabled`、满载仍 `all_busy`、900s 安全网文案与 reason_code、
  queued sweeper reason_code、派发排除与单元素定向、广播开启回归。
- 更新 `test_issue_5935_broadcast_judgement.py` / `test_issue_5978_pool_explicit.py` 中
  与新口径冲突的断言。