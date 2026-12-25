# Plan: Issue #7642

## 方案
- 在 `file_bytes._atomic_write_bytes` 中，既存目标、非硬链接、属主与当前有效 uid 相同时，以 `os.access(target, os.W_OK, effective_ids=True)` 判定目标是否可写。
- 不可写：记录 warning 后调用 `_write_in_place(target, data)`，由就地打开抛出 `PermissionError`，不执行 `os.replace`，文件内容与 inode 保持不变。
- 可写或 root（`access` 返回可写）：维持现有临时文件、恢复属主与 mode、原子替换流程。

## 影响
- `src/domains/runtime/agents/file_bytes.py`：仅新增写可达性判定与就地回退分支。
- `tests/runtime/test_issue_7642_file_bytes_readonly_atomic.py`：新增回归用例。
- 前置依赖 PR #4054 的运行时文件与测试随开发分支带入（`dev-zj` 基线未包含）。