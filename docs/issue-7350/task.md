# Issue #7350 — 任务拆解

- [x] `src/kernel/repo_identity_metrics.py`：Counter 定义、`install`、`record_invalid`。
- [x] `src/kernel/repo_key.py`：
  - `is_repo_full_name_form` / `sanitize_injected_repo_full_name`；
  - `WindowDeduper` 回退告警去重（1h，key=(非法取值, repo_key)）。
- [x] 注入入口接入校验：executor / event_pipeline / takeover / cloud_worker / scheduler。
- [x] observability 注册指标。
- [x] `tests/runtime/test_issue_7350_repo_identity_injection.py`：非法值回退、三元组自洽、
  告警去重、指标标签与计数。
- [x] 回归：既有 repo identity / env contract 用例通过。