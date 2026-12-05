# Task: Issue #6086

- [x] `issue_brief` 增补 `vcs_exists` / `vcs_checked_at`（增量字段，跨域只读口）
- [x] 新增 `issue_sync_gap` 裁决模块（exists/vcs_missing/platform_missing/unknown + 回写）
- [x] `issues detail` 输出 `vcs_check` 与平台降级读取路径
- [x] `git-repo issues get` 404 → `error_code=VCS_ISSUE_MISSING`（平台台账存在时）
- [x] `git-repo issues comments create` 404 → 可机读错误 + `allow_platform_fallback` 降级评论
- [x] 回归用例（tests/runtime/test_issue_6086_issue_sync_gap.py）
- [ ] 目标测试 + lint + check-arch 全绿
- [ ] 建 PR、Issue 评论告知、A2A QA