# Task Breakdown: Issue #3635

- [x] `service.py` 抽取同会话串行槽单一来源 helper（条件/claim SQL 片段/holder 查询）
- [x] 用 helper 替换 claim / claim_by_tag 中 11 处手工复制的 NOT EXISTS 串行槽 SQL
- [x] `_check_stale_queued_tasks` 判死前核查同会话占槽：命中跳过并记
      `waiting_serialized_session=<holder>`（id 轨 + selector 轨）
- [x] 恢复并扩展 `_STALE_QUEUED_HARD_THRESHOLD=900s` 安全网 + `_fail_task_pool_unclaimed`
      原因分类（all_busy / capability_mismatch / physically_unreachable / unclaimed）
- [x] 恢复 #1487 不可达原因四分类文案（`_classify_pool_unreachable_reasons`）
- [x] 认领侧不再凭单次可达性快照判死，保持 queued 交由 stale 窗口裁决
- [x] `scheduler.py` 600s 无会话自动重派一次（`NO_SESSION_REDISPATCH` 审计、归还槽位、
      事件回 pending），重派后仍无会话才 timeout_failed
- [x] 新增 `tests/runtime/test_issue_3635_queue_claim_judgement.py` 覆盖 4 条验收
- [x] 回归：1487 / 537 / 9495 / 1071 / repogit 等既有用例；`make lint`、`check-arch.py`