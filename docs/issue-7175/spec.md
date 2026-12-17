# Spec: Issue #7175 — obs tokens engines 无 --repo 聚合缺行/归零

来源：Issue #7175（Spec comment 210960809 + G2 复核 comment 210960940）。本文件为开发侧落
地版，与 Spec 主体一致，仅把缺陷面收敛为已实测确认的根因。

## 根因（基线代码复核确认）

1. **先截断后精确过滤**（主因）：`tokens._fetch` 用宽松 SQL 窗口 `[start-1d, end+1d]` 粗筛
   （CST/UTC 混写防御，必须保留），而 `insight public list_usage_detail_window` 的 SQL 末尾只有
   `LIMIT ?`、无 `ORDER BY` —— 无 `--repo` 时不带任何谓词、命中全表行集，超限时按存储顺序
   截断，Python 精确窗口 `[start, end]` 只能在被截断后的残集上裁剪 → 子窗口行数多于父窗口
   （3h=228 vs 单仓 1235）、长窗口整段被截掉后归零（1h/2h/24h/25h/1d=0，与 23h=16048 自相矛盾）。
   带 `--repo` 时谓词收窄行集、不触上限，故正常。
2. **窗口解析面**（顺带修正）：`tokens.window_of` 的回退分支只认 `h` 后缀，`1d` 走异常回退
   到 `DEFAULT_RANGE=24h`（数值上碰巧等价，但属未定义行为而非契约），显式支持 `d` 后缀。

## 目标行为（验收）

- `obs tokens engines --range {1h,2h,24h,25h,1d}` 窗口内有调用时 rows>0；
- 同一时刻 24h rows ≥ 23h rows、48h rows ≥ 24h rows（数据未过期前提下）；
- 1h 无 --repo 与同窗口 `obs tokens tasks` 汇总一致（engines 路由恒传 `engine_ids`、
  tasks 路由不传，属**故意的可见性口径差异**（可见引擎 ∪ 可见仓库 vs 可见仓库），
  PR 输出中说明，不改语义）；
  结案结论：本项以「口径差异已说明」结案 —— engines 传可见仓库∪可见引擎、tasks 只传
  可见仓库，可见引擎落在不可见仓库的行计入 engines 口径而不计入 tasks 口径，属可见性
  设计而非聚合缺行，端点输出语义不改；
- 3h 无 --repo 与各单仓 3h 之和口径一致（消除截断偏差）。

## 方案（标准解，非补丁）

截断问题用键集分页（keyset pagination）根治：SQL 按 `id`（PK，插入序单调）`ORDER BY id ASC`
+ `id > :after_id` 游标分页，取数循环取尽宽松窗口，LIMIT 从"总量截断"降格为"页大小"。
逐页确定性顺序使任何截断面可复现；不触 schema/DDL，不改可见性语义。

**内存边界**：宽松窗口行集随窗口线性放大（±1 天粗筛，30d 即 32 天全量），整窗物化会让
单请求内存随时延放大。取数改为逐页产出：每页读回即映射列、批量补 `issue_id`、按精确窗口
裁剪，原始行不跨页留存 —— 取数内存与页大小同阶、与窗口行数无关。增量聚合的分组状态
随分组数线性：engines 的分组数是引擎数，但每组另持 `task_id` 去重集（`group_tasks=True`
→ `_Agg._tasks`），规模随窗口内不同任务数增长；tasks/stages 的分组是窗口内不同任务与
issue×阶段组合数。故峰值内存 = 取数内存（与页大小同阶）+ 聚合状态（随分组数与组内不同
任务数线性），三路峰值都不与页大小同阶。实测（tracemalloc，行在计时前构造、单引擎分组）：
200k 行 1 个不同任务 < 0.1 MB，120k 行 120k 个不同任务 6.3 MB，200k 行 200k 个不同任务
12.6 MB。行级谓词（`run_kind`）在聚合前生效，合计与被滤掉的行无关。

**列序单源**：明细列序由 `insight.public.USAGE_DETAIL_COLS` 定义，SQL 由它拼装、读方按同一
常量取键名（游标列也按列名定位），两侧列序不再靠位置对齐。

## 范围

- `src/domains/insight/public/__init__.py`：`USAGE_DETAIL_COLS` 作列序单源（SQL 由其拼装）；
  首列 `id`、末尾 `ORDER BY id ASC`；`list_usage_detail_window` 增 `after_id` 键集参数。
- `src/domains/insight/observability/tokens.py`：`_iter_window` 逐页产出（页内精确裁剪 +
  批量补 issue_id）、`_collect` 增量分组聚合、`_fetch` 保留整窗物化口子；`PAGE_ROWS` 页大小；
  `window_of` 支持 `d` 后缀。
- `tests/insight/test_obs_tokens.py`：分页不丢行、带 repo 谓词分页、窗口解析契约、
  聚合分组合计 = 窗口合计。

Out of scope：引擎侧写入、#6485 空引擎名、routes 语义变更（口径差异保留并说明）。
