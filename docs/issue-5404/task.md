# Task: Issue #5404 执行拆解

| # | 任务 | 状态 | 备注 |
|---|------|------|------|
| 1 | docs/issue-5404 spec/plan/task 落盘 | DONE | 裁剪范围：源仓守卫 + 测试；发布侧重发归 sre |
| 2 | 源级符号对照 node 测试（红→绿） | DONE | tests/js/test_issue_5404_shell_inline_symbols.js |
| 3 | 产物级守卫脚本 check_shell_inline_handlers.py | DONE | 支持 --require-artifacts；与运行期挂载同口径（产物优先、源码回退） |
| 4 | release_pack.pack_backend 出包断言 | DONE | 复用守卫脚本同一解析函数，缺失即 [FATAL] exit 1 |
| 5 | pytest 红绿用例（tmp 树负例 + 成对树正例 + 接线断言） | DONE | tests/scripts/test_check_shell_inline_handlers.py |
| 6 | CI 登记（lint.yml 两处） | DONE | 源级 node 步骤 + Syntax gate 后产物级步骤 |
| 7 | 全量自验证（node 用例 / pytest 新增+受影响 / make lint / 敏感增量扫描） | DONE | 见 PR body |
| 8 | 建 PR（base=local-liufei）+ Issue 评论 + A2A QA | DONE | |
| 9 | 四台主控同源重建重发 | BLOCKED→sre | 发布写操作，逐台 md5+端口校验，coding 侧已交 sre |
