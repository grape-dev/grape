# Tasks: Issue #5935

- [x] `service._engine_facts`：增 `broadcast_ok` / `require_broadcast`，缺列 fail-open
- [x] `service._check_pool_engines_reachable`：透传 `require_broadcast`
- [x] `service._classify_unclaimed_reason` + `_UNCLAIMED_REASON_TEXT`：增 `broadcast_disabled`
- [x] `service._fail_task_pool_unclaimed`：透传 `require_broadcast`
- [x] `service._check_stale_queued_tasks`：定向判定 + broadcast_disabled 分流（auto 降级 / 快速失败）
- [x] `queue_starve.CandidateProbe`：增 `broadcast_off_engines`
- [x] `queue_starve.probe_claim_candidates`：候选 SQL 补广播条件、缺列回退、`no_broadcast_candidate`
- [x] `queue_starve._detail_kv` / `reason_text`：输出广播维度
- [x] 新增单测 `tests/runtime/test_issue_5935_broadcast_judgement.py`
- [x] `make lint` / `scripts/check-arch.py` / 相关既有测试全绿