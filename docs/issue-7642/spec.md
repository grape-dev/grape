# Spec: Issue #7642 — fs/write_text_file 原子替换绕过 0444 写权限

## Objective
- 修复 `fs/write_text_file` 在目标文件与写者同属主、所在目录可写时，原子替换绕过目标文件只读位（0444）的问题，使其与就地打开行为一致地抛出 `PermissionError`。
- 成功标准：同属主 + 目录可写 + 目标只读时写入抛 `PermissionError`，文件内容与 inode 均不变；root 等原本可写场景不回退。

## Scope
- `src/domains/runtime/agents/file_bytes.py` 原子替换分支：替换前校验既存目标的写可达性，不可写时回退 `_write_in_place`。
- 新增 `tests/runtime/test_issue_7642_file_bytes_readonly_atomic.py`：同属主只读拒绝、可写目标仍原子替换、root 不回退。
- 依赖：目标分支 `dev-zj` 尚未包含来源 PR #4054（`feat/issue-7181`），开发分支已纳入其运行时提交作为前置，修复才可复现与验证。

## Acceptance Criteria
- [ ] 同属主 + 目录可写 + 目标只读（0444）时，写入抛 `PermissionError`，文件内容与 inode 均不变。
- [ ] root 等原本可写场景行为不回退。
- [ ] 新增同属主只读回归用例并通过。
- [ ] 现有测试（含 `tests/runtime/test_issue_7181_file_byte_semantics.py`）全部通过。