# Task: Issue #5246

- [x] 入口校验放宽接受合法 PR 伪 id，畸形仍 400
- [x] PR 伪 id 解析 + 仓库作用域校验（会话仓库 + PR 订阅事件存在）
- [x] `ensure_pr_subscription_card` 幂等建/复用载体行
- [x] pending-review 伪 id 分支（跳过会话/飞书通知）
- [x] status get 接受伪 id 读回
- [x] detail 伪 id 读回 review_point / pipeline.review_status
- [x] 列表排除载体行 + PR 伪卡片读回 review_point/review_status
- [x] 测试：`tests/runtime/test_issue_5246_pr_pseudo_pending_review.py`（9 用例）
- [x] 测试：`tests/test_issue_2695_pending_review_invalid_id.py` 追加畸形伪 id 400 用例
- [x] 回归：4063 / 4162 / 2072 相关 / openapi / issue #252
- [x] `make lint`、`python3 scripts/check-arch.py` 通过