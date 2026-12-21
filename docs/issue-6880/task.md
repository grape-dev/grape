# Task：Issue #6880

- [x] T1 PR note 自派发抑制（预匹配之前；marker/bot 作者/Agent 前缀/出站台账）
- [x] T2 同 note 双事件派发幂等（`(repo, pr, head_sha, note_id, agent)`）
- [x] T3 `pull_request_merged` 显式/结构化归因 + Issue 存在校验，body/`issues` 列表不参与
- [x] T4 issue 侧 merged 处置分支（核验项 + 结论落点；PR 维度工作区说明）
- [x] T5 回归测试：`tests/runtime/test_issue_6880_pr_note_dispatch.py`
- [x] T6 既有相关套件回归（#4385/#5365/#5480/#4088/#6141/#496/#6102/#1579/prompt_builder）