# Task: Issue #8145 — 技能物化落盘保持原始行尾

## Task 1: 物化写路径保持原始行尾

- [x] `skill_materialize.py` 写路径设置 `newline=""`
- [x] `service.py` 打包读取设置 `newline=""`

## Task 2: 回归测试

- [x] LF 脚本物化字节不变且 bash 可执行
- [x] CRLF 文本物化字节不变
- [x] 打包读取保持原始行尾
- [x] 新用例接入 `windows-smoke.yml`
