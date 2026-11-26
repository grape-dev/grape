# Tasks: Issue #4342

- [ ] T1 编写回归单测 `tests/mgmt/test_issue_4342_profile_idempotent_save.py`（先 RED）
- [ ] T2 `grape_account_db.update_profile()`：无异常即成功（rowcount==0 幂等）
- [ ] T3 `UpdateProfileBody` 字段缺省改 None，路由按 `exclude_unset` 显式下发
- [ ] T4 回归：`tests/mgmt/test_issue_4342_profile_idempotent_save.py` + `tests/mgmt/test_user_db.py` + `tests/api/test_api_routes.py` + lint
- [ ] T5 自审查 + 敏感增量扫描 + push + PR（base=`arch-weekly-11-ljt`）+ Issue 评论 + A2A QA
