# Issue #7160 方案设计

## 架构归属

- `obs_alert_*` 归 insight 域，`runtime_credentials` 归 runtime 域；经 `runtime.public` 原语跨域读写，不直连表。
- 不新增 `status` 枚举，避免既有 `status != 'revoked'` 存活判定静默改语义；新增 advisory 列 `device_state` / `device_state_at` 仅用于展示与 gap 探测收敛。

## 改动点

1. runtime 域
   - `src/domains/runtime/migrations/runtime_credentials_device_state.py`：注册式迁移 `202612240010`，`ADD COLUMN device_state VARCHAR(24) DEFAULT 'active'`、`device_state_at VARCHAR(64) DEFAULT ''`，`_ensure_column(strict=True, raise_on_guard=True)` + post_check。
   - `schema_ddl.py`：新装库 `runtime_credentials` 建表带两列。
   - `public/__init__.py`：gap 探测行与静默名单行带出 `device_state`；新增 `mark_silent_devices(offline_pending_sec=86400, retired_sec=7d)` 幂等迁移（仅非 revoked 且 `last_seen_at` 非空）；心跳写路径（`touch_device_credential_any` / `touch_credential_metrics` / `heartbeat_consolidated` / 注册与心跳路由）恢复 `active`。
2. insight 域
   - `gap.py`：`probe_all()` 增加返回 `events`；`_probe_runtimes` 解包 `device_state`，`offline_pending`/`retired` 在升级链未完成升级前保持开放事件、升级后 resolve 不重开；新建事件回填 open 缓存。
   - `alerts.py`：`SEED_RULES.runtime_silent` 补通知与升级默认值；`seed_rules()` 插入带策略字段并对存量空配置按 `seed_source` 幂等回填；`evaluate_rules()` 合并 gap 事件进 `new_events`，并对 gap 开放事件执行升级/复推策略扫描。
   - `main.py` 与 `server_tasks.py`：30s 告警循环低频（每 10 tick / 5 分钟）调用 `mark_silent_devices`，失败仅 `loops.fail("obs_alert", e)` 不阻塞求值。
   - `alerts.py`：升级候选仅在通知实际投递成功后落 `escalated_at`；瞬时投递失败/延后保持未升级，由后续轮次继续补推并保持 gap 事件 firing；无渠道/无收件人/收件人无 chat bot 等终态不可投递同样落 `escalated_at`（记录升级已尝试），避免 gap 事件永久 firing；聚合汇总保留升级渠道与升级后级别，终态不可投递同样落 `escalated_at`。

## 测试 seam

- `gap.probe_all()` / `al.evaluate_rules()` / `al.seed_rules()` / `rt.public.mark_silent_devices()` 公开面端到端覆盖：gap firing → 通知候选/升级 → 设备状态迁移 → 收敛不重开 → 心跳恢复。