# Issue #6146 Tasks

- [x] B1 库级单飞（execution 入库语句内判重）
- [x] B2 三类轮询超时归因 + 文案（排队秒数/候选引擎数/静默秒数）
- [x] B3 最小运行时长保护（默认 60s）
- [x] C 排队阈值分层（900s/1800s < 轮询 5400s）
- [x] D 自定义密文字段放行清单（autopilot + scene → ACP）
- [x] 新增 tests/runtime/test_issue_6146_autopilot_singleflight_timeout.py
- [ ] A 技能侧（grape-skills 仓独立 PR）
