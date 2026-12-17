# Plan: Issue #7175

## 切片一：分页取数（红→绿）

1. 红：`tests/insight/test_obs_tokens.py` 新增
   `test_fetch_pages_full_window`（5 行入精确窗口，`_fetch(limit=2)` 必须返回 5 行；
   基线 SQL `LIMIT 2` 无 ORDER BY → 返回 2 行，红）。
2. 绿：
   - `public.USAGE_DETAIL_COLS`：明细列序单源，`_USAGE_DETAIL_SQL` 由它拼装；首列 `id`。
   - `public.list_usage_detail_window`：`after_id` 键集参数（独立 `AND id > ?`，不并入
     repo/engine 的 OR 组）；`ORDER BY id ASC` 置于 LIMIT 前。
   - `tokens._iter_window`：页循环 `while len(chunk) == page: after = 末行 id`，取尽宽松窗口；
     失败口径不变（异常上抛，消费方空窗口 + warning）。
   - `tokens._fetch`：整窗物化包装（`list(_iter_window(...))`），供需要整行集合的调用方。

## 切片二：窗口解析契约

- `window_of` 回退分支显式支持 `d` 后缀（×24 小时）；`h`/裸数字原样。
- 测试断言 `window_of("2d") == window_of("48h")`（基线 `2d` 落到 24h，红）、`2h/25h/48h` 时长正确。

## 切片三：流式聚合（内存边界）

- `_iter_window` 每页读回即映射列、批量补 `issue_id`、按精确窗口与 `issue_id` 裁剪后产出，
  原始行不跨页留存。
- `_collect` 增量聚合：分组累加（`_Agg`）直接产出分组行与窗口合计、分组任务数，
  行级谓词（`run_kind`）在聚合前生效。`engine_totals/task_totals/stage_totals` 消费该口，
  不再整窗物化。
- 回归 `test_totals_group_sums_match_window`：分组合计 = 窗口合计、任务数按 task_id 去重、
  engine/task 两路合计一致。
- 内存边界：取数内存与页大小同阶（原始行不跨页留存）；增量聚合的分组状态随分组数
  （引擎数/任务数/issue×阶段数）线性，且 engines 每组另持 `task_id` 去重集、随窗口内不同
  任务数增长。峰值内存 = 取数内存 + 聚合状态，三路都不与页大小同阶。

## 切片四：口径一致性回归

- 同一数据下无 --repo（global_scope）engine/task 两路合计一致；多仓 `repo_keys` 过滤路径行完整。

## 提交

TDD 红绿分提交：先 test 提交（红），后实现提交（绿），最后文档提交。

## 测试 seam 声明

切片一/三 seam = `tokens._iter_window`（流式取数口）与 `tokens._fetch`（整窗物化口）；
切片二 seam = `tokens.window_of`；切片四 seam = `engine_totals/task_totals`（路由同层聚合口）。