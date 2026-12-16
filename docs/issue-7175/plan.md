# Plan: Issue #7175

## 切片一：分页取数（红→绿）

1. 红：`tests/insight/test_obs_tokens.py` 新增
   `test_fetch_pages_full_window`（5 行入精确窗口，`_fetch(limit=2)` 必须返回 5 行；
   基线 SQL `LIMIT 2` 无 ORDER BY → 返回 2 行，红）。
2. 绿：
   - `public.list_usage_detail_window`：SELECT 首列加 `id`；`after_id` 键集参数
     （独立 `AND id > ?`，不并入 repo/engine 的 OR 组）；`ORDER BY id ASC` 置于 LIMIT 前。
   - `tokens._fetch`：页循环 `while len(chunk) == page: after = chunk[-1][0]`，取尽宽松窗口；
     失败口径不变（异常 → 空窗口 + warning）。
   - `tokens._DETAIL_COLS` 首位补 `"id"`。

## 切片二：窗口解析契约

- `window_of` 回退分支显式支持 `d` 后缀（×24 小时）；`h`/裸数字原样。
- 测试断言 `window_of("1d") == window_of("24h")`、`2h/25h/48h` 时长正确。

## 切片三：口径一致性回归

- `test_engine_task_totals_same_source`：同一数据下无 --repo（global_scope）
  `engine_totals.total == task_totals.total`，多仓 `repo_keys` 过滤路径行完整。

## 提交

TDD 红绿分提交：先 test 提交（红），后实现提交（绿），最后文档提交。

## 测试 seam 声明

切片一 seam = `tokens._fetch`（模块公开取数口，直接驱动 SQL+Python 精确窗）；切片二 seam =
`tokens.window_of`；切片三 seam = `engine_totals/task_totals`（路由同层聚合口）。
