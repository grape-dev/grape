# Issue #7013 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | heredoc 正文与引号内文本的独立掩码（保留换行，含未闭合尾部） | `src/domains/runtime/agents/command_paths.py::mask_non_shell_text` | done |
| 2 | 真实 shell 层后台操作符判定（`&` / `&&` / `2>&1` / `&>` / 转义） | 同上 `_has_background_operator` | done |
| 3 | 命令位置的后台启动器判定（`nohup` / `setsid`，含包装词前缀） | 同上 `_segment_launches_background` | done |
| 4 | 后台执行判定入口 | 同上 `is_background_command` | done |
| 5 | 回归集：复现用例 + 三种 heredoc + 引号内 `&` + 真实后台 + `&&` | `tests/runtime/test_issue_7013_heredoc_background.py` | done |
| 6 | 现有测试回归（命令解析用例 + runtime 全量） | `tests/runtime/` | done |

## 验证

- `python3 -m pytest tests/runtime/test_issue_7013_heredoc_background.py -q` → 27 passed
- `python3 -m pytest tests/runtime/test_command_paths.py tests/runtime/test_issue_6019_write_payload.py tests/runtime/test_command_audit.py -q` → 86 passed
- 复现命令经 `bash -c` 前台执行返回 stdout `{2, 3}`，判定为非后台
