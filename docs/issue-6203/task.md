# Issue #6203 任务拆解

- [x] 本地复现 15.0.1 代理握手早断 → `connection_lost` AttributeError 栈
- [x] 新增 `src/domains/runtime/im/ws_connection_lost_guard.py`（幂等 install/uninstall）
- [x] 接线 feishu / dingtalk / slack / wecom channel + feishu_async（导入即装）
- [x] `websockets>=12.0,<15` 锁定：requirements.txt / requirements-local.txt / pyproject.toml
- [x] requirements-worker.txt 固化「不声明 websockets」口径（避免破坏离线 wheels 完备性）
- [x] 回归用例 5 条（含移除守卫必失败、代理早断、接线、幂等）
- [x] 跨版本验证：15.0.1 5 passed；14.2 4 passed + 1 skip；12.0 模块 skip（install 返回 False）
- [x] `tests/runtime/im` 全量：893 passed，12 failed（11 条为改动前基线既有失败，1 条 ack 超时用例
      单独重跑 3/3 通过，属并发时序 flake）
- [ ] 自审查（5 轴 + 开源前置增量检查）后提交并建 PR