# Issue #5119 任务拆解

- [x] T1 event_store：`stage_dispatch_key` / `get_event_guard_holder` /
      `claim_stage_guard` / 陈旧守卫回收。
- [x] T2 a2a_dispatch_guard：`append_guarded_a2a_event` 原子抢占阶段守卫，
      新增 `cross_channel_active` 返回，落库失败释放。
- [x] T3 event_pipeline：移除 a2a 无条件守卫豁免（保留评论族豁免，a2a 不套 60s 通用窗）。
- [x] T4 event_pipeline：`_claim_and_dispatch_queued` 抢占守卫，冲突保持 queued。
- [x] T5 webhook + repo_key：`cross_channel_active` 门禁响应/错误码/冲突码登记。
- [x] T6 event_store + scheduler_loop：并发 running 重叠检测 + 审计/告警。
- [x] T7 新增 `tests/runtime/test_issue_5119_cross_channel_dedup.py` 覆盖 5 条验收。
- [x] T8 跑回归 + `make lint` + `scripts/check-arch.py`。