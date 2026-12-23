# Issue #4253 决策记录（pending-values）

## 已定案

- API Key 默认有效期：**90 天**（`src/api/frontend/app/src/views/AccountView.vue`
  `newKeyValidity = ref('90')`）。业务要求（2026-12-21 确认）；原分支新增的 80 天档位
  已一并移除（模板选项与 shell locales `validity_80` 均已删除），新建下拉选项为：
  当天 / 30 / 90 / 180 / 365（不再提供「永久」）。
- 新建接口有效期语义：`POST /api/settings/api-keys` 的 `valid_until` 可选；缺省或空串
  按默认 **90 天** 签发（兼容未升级的旧客户端 / 脚本）；显式传入非 ISO-8601 或早于/等于
  当前时间返回 400 `VALID_UNTIL_INVALID`。
- 存量 API Key 有效期：**永久**。`api_tokens.valid_until` 为可空列（迁移
  `202612210003 api-tokens-valid-until-v1` 只加列，默认 NULL，无回填 UPDATE），
  存量行保持 NULL；`api_key_expired(None)` 为 False，列表接口状态为 `permanent`，
  前端按 `status === 'permanent'` 展示「永久」。本次调整只改新建行为，不回溯存量。

## 待决策

- 角色能力批量查询上限 `GRAPE_AUTHZ_ROLE_CAPABILITIES_BATCH_LIMIT`：
  `<undecided: 需要角色能力批量查询规模实测>`；未配置时不设上限（与绑定列表/模拟上限口径一致），
  待前端实际批量规模与 PDP 查询耗时测量后定案。
- 能力目录缓存 TTL `GRAPE_AUTHZ_CAPABILITY_CATALOG_TTL`：
  `<undecided: 需要能力目录变更频率与陈旧容忍度测量>`；未配置时不启用缓存（每次查库），
  目录写入时仍主动失效；待测量后定案。
- 读守卫影子观察缓存 TTL `_READ_SHADOW_TTL_S` 与容量上限
  `_READ_SHADOW_CACHE_MAX`：
  `<undecided: 需要影子模式请求重复率、PDP 延迟与缓存命中率/内存上限测量>`；
  未显式配置时不启用缓存（每次观察）；仅用于 shadow 模式去重，不影响判定结果。
- 判定流水留存窗口 `GRAPE_AUTHZ_DECISION_RETENTION_DAYS`
  及 `grape_t_auth_decision_log` 分区/归档方案：
  `<undecided: 需要业务留存要求与流水增长率测量>`；未显式配置时不回收（无默认窗口），
  全接口 shadow 下每请求写一行，分区/归档方案待留存要求确定后落地，当前仅在显式配置留存窗口后由 mgmt 进程小时级回收。
- 拒绝率告警阈值（原 `GrapeAuthzDenyRateHigh` 0.5 占位规则已移除）：
  `<undecided: 需要生产拒绝率基线与噪声测量>`；待测量后决定阈值并恢复告警。

## 说明

- 本文件用于登记该需求下的非来源数值与定案结果；定案后保留记录，代码注释同步更新。
