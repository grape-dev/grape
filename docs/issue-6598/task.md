# Issue #6598 任务清单

- [x] `src/domains/runtime/routes/webhook.py`：新增 `_classify_a2a_session_failure`（`same_repo_key` 前置校验 + runtime 状态原语）
- [x] `_authorize_a2a` 末段：终态 → `token_revoked_task_finished` 信封；其余保持 `invalid_token`
- [x] 终态 WARNING 带「任务已终态」，不回显 token
- [x] `tests/runtime/test_issue_6598_a2a_auth_classification.py`（AC1–AC4/AC5）
- [x] 文档 spec / plan / task
- [x] 回归：`make lint`、`tests/runtime/test_*a2a*.py`
- [ ] PR 创建与 QA 交办

## 验证

```bash
python3 -m pytest tests/runtime/test_issue_6598_a2a_auth_classification.py -q   # 4 passed
make lint                                                                        # 36 passed
```