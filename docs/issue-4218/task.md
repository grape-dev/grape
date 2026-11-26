# Issue #4218 任务拆解

| # | 任务 | 文件 | 验收 |
|---|------|------|------|
| 1 | 异常分类与 port 名提取 | `src/domains/runtime/engine/branch_guard.py` | 识别 `PortNotBound` 并回带 port 名 |
| 2 | 钩子进程端口自愈 + 重试 | 同上 | unbound → bind 后重试成功，正常 push 不受影响 |
| 3 | cannot-verify 默认 fail-closed / 显式放行 | 同上 | 阻断文案含原因/port/恢复指引；env 放行可用 |
| 4 | 顶层兜底分层（PortNotBound ≠ 判断异常） | 同上 | `hook_main` 对 PortNotBound 返回 1（显式放行返回 0） |
| 5 | 钩子模板版本递增 | 同上 | 2028-10，存量钩子重写升级 |
| 6 | 回归测试 | `tests/test_issue_2028_branch_guard_fail_open.py` | 正常/阻断/放行/自愈/不回退全覆盖 |