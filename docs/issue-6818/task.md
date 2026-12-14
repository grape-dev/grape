# Issue #6818 — 任务拆解

1. [测试·红] `tests/insight/test_issue_6818_obs_health_readonly.py`
   - get_ops_overview 调 runtime public `get_health_score` 必带
     `allow_compute=False`（spy 断言，当前红：现实现不带该参）。
   - 无档返回 None → `runtimes.list[].health_score` 为 None（回退展示）。
   - 后台 scorer：`_refresh_all_loop` 逐引擎调用 `_compute_and_persist`。
2. [实现·绿] `src/domains/insight/routes/dashboard.py`：健康分取值改
   `allow_compute=False`，None 分支置 `health_score=None`。
3. 回归：tests/insight（dashboard/obs 相关）+ tests/runtime/test_health_scorer*
   + test_3927_lock_scope.py 全过。
4. 文档：spec/plan/task（本目录）；PR body 带实测 `Ran N tests`。
