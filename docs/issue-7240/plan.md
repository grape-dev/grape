# Issue #7240 · 方案设计

## 模块划分

新建 `src/domains/runtime/engine/shell_lex.py`，只承载 shell 词法原语，不依赖
`payload_guard`：

| 原语 | 职责 | 原实现 |
|------|------|--------|
| `undouble_quotes` | 整串 shell 引用还原：相邻引号段拼接、单/双引号段、`$'...'`/`$"..."`、反斜杠转义 | `payload_guard._undouble_quotes` |
| `strip_quotes` | 单 token 还原为词面值，用于命令词、文件名、选项等比对 | `payload_guard._strip_quotes` |
| `unwrap_quotes` | 整段脚本的外层配对引号解包，用于 `bash -c` / `eval` 内联脚本 | `payload_guard._unwrap_quotes` |
| `split_segments` | 引号感知的 `|` / `;` / `&&` / `||` / 换行切段 | `payload_guard._split_quoted_aware` |
| `word_tokens` | 引号与命令替换/参数展开/反引号感知的词切分 | `payload_guard._shell_word_tokens` |

`decode_ansi_c` 一并移入模块，供 `printf` / `echo -e` 输出候选重建复用。

## 漏判根因与修复

根因：`_segment_command_parts` 先按空白切词，`_command_index` / `_unwrap_quotes` 只做
外层配对剥壳且限三层；词法还原在 `_undouble_quotes`（路径/回显侧）与 `_strip_quotes`
（文件名侧）各自成形，命令词定位读到的仍是带引号/被截断的词。

修复：

- `_command_index` 与 `_segment_command_parts` 改用 `word_tokens` 切词、`strip_quotes`
  还原命令词与启动器词，命令名与 `payload_guard` 其余还原入口同口径。
- 删除 `_strip_quotes`，各调用点直接改走 `shell_lex.strip_quotes`：先
  `undouble_quotes(...).strip()`，再剥除残余未配对的边沿引号（`strip("\"'")`），消除
  各处还原对同一词给出不同结果。
- `unwrap_quotes` 不再固定三层：循环剥离直到首尾不再成对，终止由串长严格递减保证。
- `_inline_script` 的内联脚本还原改用 `undouble_quotes`，与词法还原口径一致。
- `_command_basename` 改走 `shell_lex.strip_quotes(tok).rsplit("/", 1)[-1]`，与
  `_segment_command_parts` 的命令词还原同口径。
- `_fetch_output_files` / `_python_readonly` / 操作数识别统一走 `strip_quotes`，选项判断
  先还原再判前缀。

## 行为边界

- `scan` / `is_blocked` / `blocked_kinds` 签名与返回值不变。
- 引号内文本不做二次命令解析的既有语义保持不变（切段仍为引号感知）。
- 仅保留 `payload_guard._unwrap_quotes` 单个别名（`= shell_lex.unwrap_quotes`）供按私有名
  引用的调用方兼容。

## 测试

新增 `tests/runtime/test_issue_7240_payload_guard_shell_lex.py`：

- 三处还原入口对多层引号包裹的同一命令名给出一致结果；
- 多层引号/相邻引号拼接/ANSI-C 引用的 `curl` 下载后执行场景命中 `remote_fetch_exec`；
- 内联脚本下相邻引号拼接与未配对引号命令名的正向用例，`_command_basename` 与
  `_segment_command_parts` 对同一命令词还原一致；
- 引号内仅为文本的负向守卫不误杀。