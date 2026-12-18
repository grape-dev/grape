# Plan: Issue #6738

## 传参设计

| 路径 | 改动 |
|---|---|
| 主路径 | 删除 `cmd.append(prompt)`；`run_once(..., stdin_text=prompt)` |
| session-not-found retry | 删除 `cmd_retry` 尾参 prompt；`run_once(..., stdin_text=prompt)` |

prompt 经子进程 stdin 传入并对齐 `engine/opencode.py` 的 `prompt_via_stdin=True`（写入 UTF-8 字节后关闭管道），彻底消除「以 `-` 开头被当作选项」的歧义。

## `_ndjson_common.run_once` 的 stdin 投递
- 新增可选参数 `stdin_text`：非 None 时 `stdin=PIPE`，否则保持原有继承行为（codearts 等调用方不受影响）。
- 写入放在独立线程：prompt 可能大于管道缓冲，子进程也可能先产出 stdout 再读取 stdin；若在读取循环外同步写入，双方会互等。
- 写入失败（子进程提前退出）记录一行 stderr，不静默吞掉；超时与正常收尾都会 join 写入线程。

## 回归测试（`tests/runtime/test_issue_6738_opencode_wrapper_stdin.py`）
以 fake `opencode` 复现 CLI 语义：未知/`-` 开头的位置参数打印 usage 并 exit=1；仅从 stdin 读取 message。
- `-` 开头 Markdown 列表 prompt → exit 0，文本事件回显 prompt。
- 普通多行 prompt → exit 0。
- 带 session 且首次返回 `session not found` → retry 路径经 stdin 成功，输出含 retry 提示。