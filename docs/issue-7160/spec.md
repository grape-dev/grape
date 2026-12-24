# Issue #7160 需求文档

## 目标

消除长期静默设备产生的僵尸 `runtime_silent`（`gap_runtime`）firing：设备静默超过 24h 进入设备生命周期状态 `offline_pending`，对应 gap 事件自动收敛且不再重开；gap 事件接入既有通知与升级链，长静默（>24h）至少产生一次升级；心跳恢复后设备状态回落 `active`。

## 范围

- 第一期（本单交付）：
  1. `gap.probe_all()` 返回本轮新建 gap 事件，`evaluate_rules()` 将其并入统一 `new_events` 与策略扫描（升级/复推），通知出口复用 `notify_fired_events`。
  2. `runtime_silent` 种子规则补 `notify_channels=feishu` 与 `escalate_json={"after_sec":86400,"severity":"critical","channels":"feishu"}`；存量行仅在渠道/升级为空且 `seed_source='GrapeGapRuntimeSilent'` 时幂等回填，不覆盖人工配置。
  3. gap 探测在建 firing 前读取设备生命周期状态：`offline_pending` / `retired` 维度直接 resolve 且不再重开；若存在开放事件且配置了升级但尚未升级，先保持 firing 待升级链完成升级后再收敛。
- 第二期核心承载（随本单落地数据与写原语，管理面可独立推进）：
  4. `runtime_credentials` 新增 advisory 列 `device_state`（`active`/`offline_pending`/`retired`）与 `device_state_at`，走注册式迁移与 schema DDL；新增 runtime 公共原语 `mark_silent_devices` 与心跳恢复回落 `active`；永不自动 `revoked`/删除。
  5. L2 静默名单暴露 `device_state`；确认下线沿用既有凭据吊销接口，恢复由心跳自动完成。

## 验收标准

- 静默 >24h 设备进入 `offline_pending`，gap 事件在升级链完成升级后 resolved 且后续轮次不再重开；
- 心跳恢复后 `device_state` 回落 `active`；
- firing gap 事件进入通知候选且默认升级配置（86400s → critical）生效；存量空配置幂等回填且不覆盖人工配置；
- `status='revoked'` 设备不迁移、不产生 firing；
- 现有 `tests/insight/test_obs_gap.py`、`tests/insight/test_obs_alerts.py` 回归全绿。