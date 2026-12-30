# Issue #7862 — 前端慢接口治理 Spec

## 目标
对 6 个前端慢接口完成根因定位与性能优化，复用同一前端监控口径（faro.tracing.fetch，路由模板聚合，24h 窗口）验证 p95 与累计等待下降，且响应语义不变。

## 基线（2026-12-23 09:23 ~ 2026-12-24 09:23 CST）
| 接口（路由模板） | 调用次数 | p50 | p95 | >3s 占比 | 累计耗时(s) |
|---|---:|---:|---:|---:|---:|
| `/api/settings/agent-runtimes` | 438 | 1.5s | 11.1s | 24.0% | 1,306 |
| `/api/engines/meta` | 1,267 | 128ms | 2.8s | 4.4% | 659 |
| `/api/settings/agent-runtimes/{id}` | 65 | 1.1s | 6.5s | 13.8% | 121 |
| `/api/settings/runtime-devices` | 114 | 562ms | 3.6s | 7.0% | 120 |
| `/api/runtime/admin/machine-health` | 55 | 660ms | 2.9s | 5.5% | 59 |
| `/api/settings/agent-runtimes/refresh` | 15 | 294ms | 10.1s | 6.7% | 36 |

## 范围
- `src/domains/mgmt/routes/settings.py`：agent-runtimes、agent-runtimes/{rid}、runtime-devices、refresh 出口及设备视图装配
- `src/domains/mgmt/routes/engines.py`：engines/meta
- `src/domains/runtime/routes/runtime.py`：machine-health 概览
- `src/domains/runtime/public` / `src/domains/runtime/engine`：批量取数、descriptor 注册表、实例名批量派生
- `src/domains/mgmt/user/local_runtimes.py`：本机探测单飞
- 回归测试：`tests/runtime/test_issue_7862_slow_endpoint_batching.py`

## 非目标
- 不改变列表可见性 / 分页 / 筛选 / 健康统计语义
- 不改动派发决策、任务成败判定、凭据签发
- 不治理 SSE 长连接与清单外接口

## 验收标准
- [ ] 6 个接口逐项给出根因与修复（见 plan.md）
- [ ] 同一前端监控口径复测 24h：各接口 p95 与累计等待较基线下降，核心接口 p95 ≤ 1s（未达标项说明约束与阶段目标）
- [ ] 现有行为语义不变，相关回归测试通过
