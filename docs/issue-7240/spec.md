# Issue #7240 · payload_guard shell 词法收敛（A8）

## 目标

将 `src/domains/runtime/engine/payload_guard.py` 中并存的 shell 词法实现收敛为单一模块
`src/domains/runtime/engine/shell_lex.py`，各处改为复用；修复命令名被多层引号包裹时
`blocked_kinds` 为空的漏判。

## 现状

- `payload_guard.py` 内多套引号还原/解包/分词并存：`_undouble_quotes`、`_strip_quotes`、
  `_unwrap_quotes`、`_split_quoted_aware`、`_shell_word_tokens`，同一词在三处得到不同结果。
- `_unwrap_quotes` 固定只剥三层，`_segment_command_parts` 按空白切词后只做外层配对剥壳，
  未做整词 shell 还原。`''''curl''''`、`cu''rl`、`$'\x63url'` 等 shell 等价命令名无法识别，
  `curl` 下载脚本后执行的 `remote_fetch_exec` 漏判（base 分支同样存在）。

## 期望行为

- 统一模块提供单 token 引号剥离、多层引号解包、引号感知分词三类原语，`payload_guard`
  只消费该模块结果，无重复实现残留。
- 多层引号包裹（含多轮同种引号、相邻引号拼接、ANSI-C 引用）的命令名还原后能被识别，
  `blocked_kinds` 不再为空。
- 公共 API `scan` / `is_blocked` / `blocked_kinds` 行为不变，既有测试无回归。

## 验收标准

- [x] 统一 shell 词法模块落地，原词法入口改为复用，无重复实现残留。
- [x] 多层引号包裹命令名的三处还原入口结果一致，含 `curl` 下载后执行正向用例。
- [x] payload_guard 相关测试全部通过，无行为回归。

## 测试摘要

- `tests/runtime/test_issue_7240_payload_guard_shell_lex.py`：27 passed。覆盖多层引号/
  相邻引号拼接/ANSI-C 引用的 `remote_fetch_exec` 正向用例、内联脚本下相邻引号拼接与
  未配对引号的命令名用例、`_command_basename` 与 `_segment_command_parts` 同口径断言、
  引号内文本负向守卫。
- 相邻套件 `tests/runtime/test_202611250013_payload_guard_uuid_pk.py`、
  `tests/runtime/test_issue_3818_payload_guard_migration.py`、
  `tests/runtime/test_issue_3818_payload_guard.py`、`tests/runtime/test_issue_7105_payload_guard_echo.py`
  全量运行：除 `test_issue_7105_payload_guard_echo.py` 两条 autopilot 路由用例因
  `_check_task_access` mock 签名漂移失败（在 dev@2604d09c 上同样失败，与本改动无关）外
  全部通过。

## 优先级

P2（tech-debt，存量）