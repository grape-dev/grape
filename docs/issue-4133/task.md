# Task: Issue #4133 — issue_comment 派发按 comment id 幂等去重

- [ ] `src/domains/runtime/comment_dispatch_ledger.py`：观察行登记 + 幂等/陈旧判定 + 重派闸门
- [ ] `src/domains/runtime/migrations/comment_dispatch_ledger.py`：202612230002 建表迁移
- [ ] `src/api/db_setup.py`：注册迁移
- [ ] `event_pipeline._stage_admit`：入口登记评论事实（早于终态/自循环守卫）
- [ ] `event_pipeline._stage_dispatch_2`：派发闸门接入（duplicate / stale 留痕短路）
- [ ] `pipeline/redispatch_flow._redispatch_self_loop_and_dedup_guards`：重派侧拒绝复活已派发/stale 评论
- [ ] 单测：同 comment 幂等、止链后旧件 stale、同作者更晚评论 stale、正常新评论放行、
      时间戳缺失放行、可重试接管、重派闸门
- [ ] 文档：spec / plan / task

## 验证命令
```bash
python3 -m pytest tests/runtime/test_issue_4133_comment_dispatch_dedupe.py -q
python3 -m pytest tests/runtime/test_issue_4088_comment_dispatch_idempotency.py -q
python3 -m pytest tests/runtime/test_issue_5480_comment_dispatch_dedup.py -q
```