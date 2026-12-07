# Plan: Issue #6019

## 问题定位

写文件命令正文（heredoc / 引号数据）被当作整条命令文本的一部分，下游目标路径
解析与服务类命令/长驻进程关键字扫描会误命中代码内容，命令报「从命令中解析目标
路径失败」或长驻 hint 误置位。

## 实现步骤

1. `command_paths.py`
   - 统一 heredoc 扫描：`_heredoc_blocks` 支持同行多 heredoc 顺序消费，
     `mask_heredoc_bodies` 合并区间做等长掩码。
   - 统一引号扫描 `_quoted_span_end`，供 python -c、重定向 token、分段与数据
     字面量剥离复用。
   - 新增 `is_file_write_command` / `command_for_process_scan`。
   - `command_for_process_scan` 先在原始文本上判定未闭合 heredoc 尾部，再掩码
     闭合正文，避免多 heredoc 区间合并后的二次扫描误判。
2. `stall_observe.py`
   - 新增 `_tool_use_scan_blob`：写文件工具只扫工具名；bash 命令过
     `command_for_process_scan`；无法解析入参保守扫描。
3. 测试
   - `tests/runtime/test_issue_6019_write_payload.py`：写文件识别、正文掩码、
     多 heredoc、tee/printf、反馈提交、长驻 hint、真实命令不回退。
   - 既有 `test_command_paths.py` / `test_command_audit.py` /
     `test_issue_4412_stall_observe.py` 保持全绿。

## 边界

- `extract_write_targets` 语义不变。
- 解释器内联脚本（`bash -c 'pytest'`、`python -c '...'`）是真实执行命令，不剥离。