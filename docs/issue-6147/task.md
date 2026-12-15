# Issue #6147 Task Breakdown

1. [x] 新增 `_safe_uid` 安全整型化原语（UUID → 0 + 原串）。
2. [x] `_scope_covers(scope='user')` 改为字符串匹配优先 + 数值兜底。
3. [x] `_uid_of` 用 `norm_uid` 归一，去掉裸 `int()`。
4. [x] `probe_claim_candidates` 接收原始 `user_id`，covering / broadcast_off 改安全解析。
5. [x] `sweep_queue_starved_once` 循环体逐任务独立 try/except + 结构化诊断。
6. [x] 入队闸门跳过日志结构化。
7. [x] 新增回归用例（UUID/整型 user_id、scope=user 字符串匹配、逐任务隔离）并跑通。