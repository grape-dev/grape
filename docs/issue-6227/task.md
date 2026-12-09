# Issue #6227 — 任务拆解

1. [x] 盘点派发入口汇聚点与既有幂等能力（a2a_dispatch_guard /
   a2a_dispatch_idempotency / event_store 台账）。
2. [ ] `a2a_dispatch_idempotency` 新增同源键、原子 claim、skip 留痕。
3. [ ] `run_a2a_dispatch` 接入同源幂等闸（终态重放之后、根因归并之前）。
4. [ ] 回归用例：同刻两条同源 a2a_event 只派发一次 + skipped 可追溯 +
   force/reissue 放行。
5. [ ] 跑 `tests/runtime` 相关用例 + `make lint` + `scripts/check-arch.py`。
6. [ ] 自审查、敏感信息增量扫描、提交推送、建 PR、Issue 评论、A2A QA。