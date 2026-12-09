# Issue #5220 待决策数值（pending-values）

落地来源：MR !3138 第 1 轮线上清单 B2（占位法，同 !3080/!3084 第 1 轮口径）整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_ROOT_CAUSE_CACHE_TTL_SECONDS = 60`（`src/api/a2a_dispatch_guard.py`，定义处，
  env `A2A_ROOT_CAUSE_CACHE_TTL_SECONDS` 可覆盖）：
  <undecided: 需要根因缓存命中窗口的访问间隔实测（窗口过短→同根因重复复核查询，
  过长→跨窗口漏判同根因归并）>。当前 60 为临时工作值。

- `_OPEN_PR_SCAN_MAX_PAGES = 5`（同上文件，env `A2A_OPEN_PR_SCAN_MAX_PAGES` 可覆盖）：
  <undecided: 需要开启状态 PR 分页扫描的页数分布与 API 配额占用实测>。
  当前 5 为临时工作值。

- `_SIBLING_ISSUE_SCAN_LIMIT = 200`（同上文件，env `A2A_SIBLING_ISSUE_SCAN_LIMIT`
  可覆盖）：
  <undecided: 需要同仓兄弟 issue 数量分布（p50/p99）实测>。当前 200 为临时工作值。

- `_INFLIGHT_FETCH_TIMEOUT_SECONDS = 8`（同上文件，env
  `A2A_INFLIGHT_FETCH_TIMEOUT_SECONDS` 可覆盖）：
  <undecided: 需要在途任务查询耗时 p99 实测（过长→fail-open 前阻塞派发，
  过短→把慢查询误判为候选查询失败）>。当前 8 为临时工作值。

- `_ROOT_CAUSE_ANNOTATED_CACHE_CAP = 500`（同上文件，env
  `A2A_ROOT_CAUSE_ANNOTATED_CACHE_CAP` 可覆盖）：
  <undecided: 需要标注缓存 (repo,agent,关键词) 键基数峰值实测>。
  当前 500 为临时工作值。

- `_ROOT_CAUSE_CACHE_MAX_ENTRIES = 1000`（同上文件根因缓存整表清空阈值，
  env `A2A_ROOT_CAUSE_CACHE_MAX_ENTRIES` 可覆盖；MR !3138 第 2 轮补登——
  原为内联 `> 1000` 硬编码漏登）：
  <undecided: 需要在途根因缓存键基数峰值实测（现策略为超限整表清空，
  可评估改 LRU 渐进淘汰）>。当前 1000 为临时工作值。
