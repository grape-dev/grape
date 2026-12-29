# Issue #7972 — 任务拆解

Target Branch: dev

- [x] 审计 Issue 列举的跨平台文本 IO 调用点。
- [x] 为 cloud_worker.py、agent.py、crypto.py、codearts_acp.py 补 encoding="utf-8"。
- [x] 为 sandbox 模块 audit/bootstrap/overlay/stage2/backends 补 encoding="utf-8"。
- [x] 新增非 UTF-8 默认编码环境回归测试。
- [x] 审计日志读取兼容存量旧默认编码（GBK）文件，写侧初始化迁移为 UTF-8 并补存量样本回归（F1/REQ-D02）。
- [x] 运行相关模块既有测试与新增测试。
