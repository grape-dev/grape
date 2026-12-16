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
- 3h 无 --repo 与各单仓 3h 之和口径一致（消除截断偏差）。

## 方案（标准解，非补丁）

截断问题用键集分页（keyset pagination）根治：SQL 按 `id`（PK，插入序单调）`ORDER BY id ASC`
+ `id > :after_id` 游标分页，`_fetch` 循环取尽宽松窗口，LIMIT 从"总量截断"降格为"页大小"。
逐页确定性顺序使任何截断面可复现；不触 schema/DDL，不改可见性语义。

## 范围

- `src/domains/insight/public/__init__.py`：`_USAGE_DETAIL_SQL` 增列 `id`、追加
  `ORDER BY id ASC`；`list_usage_detail_window` 增 `after_id` 键集参数。
- `src/domains/insight/observability/tokens.py`：`_fetch` 分页取尽；`window_of` 支持 `d` 后缀；
  `_DETAIL_COLS` 对齐新列序。
- `tests/insight/test_obs_tokens.py`：红测试（分页不丢行）+ 窗口解析契约。

Out of scope：引擎侧写入、#6485 空引擎名、routes 语义变更（口径差异保留并说明）。
