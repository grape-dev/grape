# Plan: Issue #5991 — 写入正文与执行命令分离

> 对应 `spec.md` | 开发基线：`weekly-mys` | 分支：`feat/issue-5991`

## 方案

1. `command_paths.py`
   - `is_file_write_command(command)`：基于 `extract_write_targets` + 段首命令词
     （`tee/dd/cp/mv/install`，不含 touch/truncate/裸 sed）+ heredoc 数据载体
     识别写文件型调用。
   - `command_for_process_scan(command)`：写文件型调用先 `mask_heredoc_bodies`，
     再剥离未闭合 heredoc 尾部；引号数据剥离**逐段**进行（尊重引号，不跨
     `;`/`&&`/`|`），仅对 echo/printf/cat/tee/sed 段生效，非写文件调用原样返回。
   - 单一 heredoc 区间扫描 `_heredoc_blocks` 与单一引号扫描 `_quoted_span_end`
     复用，消除重复实现。
2. `stall_observe.py`
   - 新增 `_tool_use_scan_blob`：写文件工具（精确工具名集合）只返回工具名，
     `path`/正文均不参与扫描；bash 命令经 `command_for_process_scan`；
     解析失败回退旧文本。
   - `compute_progress_snapshot` 的长驻关键字扫描改用该构造器。
3. 测试
   - `tests/runtime/test_issue_5991_write_payload.py`：
     写文件识别、正文剥离、目标路径解析 + 长驻扫描联合的用户可见验收、复合命令
     （写入段 + 执行段）真实长驻仍识别、写工具 path 不误报、命令词范围收敛。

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