# Task: Issue #5126 — 探活 impl 注册守卫与健康分口径对齐

- [x] T1 `src/domains/runtime/engine/descriptor.py`：加载期校验 acp_handshake 的 `probe.impl` 已注册（惰性 import，错误含 canonical+impl）
- [x] T2 `src/domains/runtime/engine/health.py`：新增 `is_engine_reachable`（复用 `engine_health_ok` + 远端 probe_status 闸）
- [x] T3 `src/domains/runtime/engine/health_scorer.py`：`_fetch_heartbeat` 远端改用 `is_engine_reachable`；本机 direct 分支 6 列可用时改用 `engine_health_ok`（installed+healthy）并叠加 `PROBE_FAILURE_STATUSES` 闸，仅 3 列旧库回退保留 status 口径
- [x] T4 新增 `tests/runtime/test_5126_codearts_acp_probe_registration_guard.py`（未注册→报错、已注册→通过；offline+total=0→0、online→100、probe failed/fail→0、新库 healthy=NULL→0、本机 healthy=0/probe=failed→0、本机 installed=0→0、本机 healthy=1→True、旧库兼容）
- [x] T5 回归：`tests/runtime/test_health_scorer.py`、`test_engine_descriptor*.py`、`test_probe_dispatch.py` 全绿；`scripts/engine_descriptor_drift.py` 零漂移
- [ ] T6 部署后 SRE 复跑探针：codearts-acp 实例 probe_status=ok、health_score 与 probe 一致、事件流出现成功记录
