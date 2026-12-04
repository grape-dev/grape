# Plan: Issue #5991 — 写入正文与执行命令分离

> 对应 `spec.md` | 开发基线：`weekly-mys` | 分支：`feat/issue-5991`

## 方案

1. `command_paths.py`
   - `is_file_write_command(command)`：基于 `extract_write_targets` + 段首命令词
     （`tee/dd/cp/mv/install/...`）+ heredoc 数据载体识别写文件型调用。
   - `command_for_process_scan(command)`：写文件型调用先 `mask_heredoc_bodies`，
     再剥离未闭合 heredoc 尾部与 `echo/printf/cat/tee/sed` 引号数据；非写文件
     调用原样返回。
2. `stall_observe.py`
   - 新增 `_tool_use_scan_blob`：写文件工具只扫路径；bash 命令经
     `command_for_process_scan`；解析失败回退旧文本。
   - `compute_progress_snapshot` 的长驻关键字扫描改用该构造器。
3. 测试
   - `tests/runtime/test_issue_5991_write_payload.py`：
     写文件识别、正文剥离、写正文不误报长驻、真实长驻命令仍识别、入参降级。

## 回归约束

- `extract_write_targets` 行为不变（Issue #757/#2693 契约）。
- 解释器内联脚本（`bash -c 'pytest'`、`python -c '...'`）不作为写入正文剥离，
  避免真实长驻命令漏识别。
- `python3 -m http.server`、`pytest`、`npm install` 仍命中
  `_LONG_RUNNING_TOOL_TOKENS`。

## 测试策略

- 纯函数 + `compute_progress_snapshot` 单测，无 DB/网络。
- 回归：`pytest tests/runtime/test_issue_5991_write_payload.py
  tests/runtime/test_command_paths.py tests/runtime/test_command_audit.py
  tests/runtime/test_issue_4412_stall_observe.py -q`
- 门禁：`make lint`、`python3 scripts/check-arch.py`。