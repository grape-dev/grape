# Plan: Issue #5126 — 探活 impl 注册守卫与健康分口径对齐

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| descriptor 校验时机 | 运行期 probe 失败 / 加载期校验 | 加载期 `_validate` 校验 | 缺口必须在 onboarding 前显性失败，避免「注册成功、探活恒失败」 |
| 依赖方向 | 模块级 import / 惰性 import | 惰性 import `probe_dispatch._ACP_IMPLS` | descriptor 是低层模块，模块级 import 形成环 |
| 错误信息 | 只报 impl / 带 descriptor 上下文 | 文件路径 + canonical + impl + 已注册集合 | 现场可直接定位部署剪枝 |
| 可达性真源 | 再写一套心跳判定 / 复用 health | `health.is_engine_reachable` = `engine_health_ok` + 远端 probe 闸 | #1487 根因就是派发/认领各拿一把尺子 |
| probe 闸粒度 | 所有非 ok 都失效 / 仅 failed | `probe_status ∈ PROBE_FAILURE_STATUSES`（fail/failed/spawn_failed/model_unreachable）失效；degraded 放过 | worker 实际上报 `fail`（不是 `failed`），与认领侧同一判据；degraded 语义为「可认领但降权」，不扩大打击面 |
| 本机 direct 分支 | 统一走 engine_health_ok / 保留 status 口径 | 保留 `status=online` 分支 | 本机无 15s 心跳，套心跳阈值会长期误判失联（seq#2310 停摆） |
| 旧库兼容 | 直接失败 / 回退旧快照 | 缺列时回退 3 列心跳口径 | 迁移未跑的库不因列缺失把全部引擎判死 |
| 坏 descriptor 处置 | 抛异常中断 _load（全灭）/ 隔离跳过 | 隔离跳过：log.error + registry.invalid + 兄弟引擎照常加载 + WARN 汇总 | QA 复审 Required：现场形态（坏 descriptor 在树）下硬失败会把单引擎故障放大成全机引擎不可用 |
| invalid 可见性出口 | 仅进程内记录 / 上报服务端 | 本 PR：WARN 汇总 + /api/engines/meta invalid 段；worker 侧上报不在本 PR | 避免一次性改动面过大（register payload + DB 列 + 迁移取号），缺口单独 issue 裁决 |

## 数据流
```
EngineDescriptorRegistry._load
  └─ _validate(d, path, canonical)
       └─ probe.mode=acp_handshake → impl ∈ probe_dispatch._ACP_IMPLS ?
            否 → DescriptorValidationError(path, canonical, impl)

health_scorer._fetch_heartbeat(runtime_id)
  └─ SELECT credential_id, status, last_seen_at, healthy, installed, probe_status
       ├─ cred=0  → 6 列行：installed+healthy 且 probe_status ∉ PROBE_FAILURE_STATUSES
       │            （3 列旧库回退 status == "online" 心跳口径）
       └─ cred>0  → health.is_engine_reachable(...)
                     ├─ engine_health_ok（status/healthy/心跳新鲜）
                     └─ probe_status ∉ PROBE_FAILURE_STATUSES（fail/failed/spawn_failed/model_unreachable）
  → heartbeat_alive=False → _compute_and_persist score=0
```

## 影响面
- `src/domains/runtime/engine/descriptor.py`：新增加载期注册校验 + 坏 descriptor 隔离（invalid 记录 + WARN 汇总）。
- `src/domains/runtime/engine/health.py`：新增 `is_engine_reachable`（不改既有函数）。
- `src/domains/runtime/engine/health_scorer.py`：`_fetch_heartbeat` 口径对齐，返回语义不变（bool）。
- `src/domains/mgmt/routes/engines.py`：`/api/engines/meta` 新增 `invalid` 响应段（加法式接口变更，前端可无分支消费）。
- `tests/runtime/test_5126_...py`、`tests/api/test_5126_...py`：新增回归（已入 lint.yml）。

## 回滚
判定/隔离均为新增/替换局部逻辑，回滚即恢复 `_fetch_heartbeat` 的 last_seen-only 口径并移除
descriptor 注册校验；无 DDL、无迁移。接口面仅 `/api/engines/meta` 的加法字段，回滚移除即可。
