# Task: Issue #5991

- [x] T1 `command_paths.is_file_write_command` 写文件型调用识别
- [x] T2 `command_paths.command_for_process_scan` 写入正文剥离（闭合/未闭合 heredoc
      + 数据字面量）
- [x] T3 `stall_observe._tool_use_scan_blob` 写文件工具正文不参与长驻扫描
- [x] T4 回归用例：写正文含 `start(...)`/`pytest`/`build` 不误报；真实长驻命令仍识别
- [x] T5 回归：command_paths / command_audit / stall_observe 全绿
- [x] T6 门禁：`make lint`、`scripts/check-arch.py` PASS