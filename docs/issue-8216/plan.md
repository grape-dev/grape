# Plan: Issue #8216 — 技能详情按名称/仓库作用域解析与可行动错误

## 方案

`get_skill_detail_by_id` 在非数字标识解析为 skill_id 时，`repo` 查询参数缺省不再直接置空，而是回退 `bound_repo_key(user)` 提供的会话绑定仓库；显式 `repo` 仍走 `_resolve_repo_key` 并优先。`resolve_skill_id` 只在给定作用域内按 user > repo > official 解析，跨仓同名不会误命中。解析失败分支返回保持 `{code, message}` 结构的 404，message 追加补 `--repo` 或改用数字 `skill_id` 的指引。同时恢复 `#4260` 的空值/`undefined`/`null` 哨兵 400 拦截。

## 改动文件

- `src/domains/mgmt/routes/skills.py`：详情名称解析回退绑定仓库、可行动 404 文案、哨兵 400 拦截。
- `tests/api/test_issue_8216_skills_detail_name_repo_scope.py`：新增端到端回归用例。
- `tests/mgmt/test_issue4260_skill_id_sentinel.py`：404 文案断言同步为可行动指引。

## 验收

运行新增用例与 `tests/mgmt/test_issue4260_skill_id_sentinel.py`、`tests/api/test_issue_3924_repo_skill_readback.py`、`tests/api/test_issue_4018_skills_auth_predicate_and_contract.py` 验证通过。
