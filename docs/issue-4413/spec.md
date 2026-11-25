# Spec: Issue #4413 — OBS 写入/读取失败可诊断性整改

来源：Issue #4413 原始描述 + issue Agent 已发布 Spec（Issue 评论 203848216）。
本文件为 coding 侧落地摘要，权威需求以 Issue 内 Spec 评论为准。

## Objective

把「OBS 写/读突发 403 被吞成通用 502/500」变成可诊断、可告警、不误导的故障面：

- 任一条 OBS 非 2xx 都能在 ERROR 日志与（技能上传的）502 响应体里定位到
  `op + key + status + errorCode + errorMessage + requestId`；
- 技能门禁（`verify_skill_materializable`）在 403/5xx 时输出「OBS 访问失败（非缺包）」，
  不再提示 `re-upload the skill package`；
- `grape_obs_op_failures_total{op,status,kind}` 进入 `/metrics`，5 分钟窗口内
  403/5xx 失败率超阈值即告警。

## 现状（缺陷，2026-11-25 生产实测 17:00–18:00 CST）

| 现象 | 本小时 | 代码位置 |
|---|---|---|
| 技能上传/更新 502（web） | 50 请求 | `src/domains/mgmt/routes/skills.py` 502 兜底只回 detail，不写 ERROR |
| 附件预上传 500 | 4 | `issues_center._attach_save` → `storage.save_bytes` 抛错无结构化上下文 |
| 技能门禁阻断 `no readable obs object` | 52 | `src/domains/runtime/engine/service.py:1436/1442` 把存储故障说成缺包 |
| 显式 `putObject … status=403` | 15 | `src/domains/runtime/storage/obs.py:72` 只抛 `status=` |

## 需求分解（S1–S7）

- **S1** `obs.py` 统一失败出口：提取 `status / errorCode / errorMessage / requestId`，
  `log.error("obs_op_failed op=… key=… status=… errorCode=… requestId=…")`，
  并抛携带这些字段的 `StorageError`。
- **S2** 分档唯一口径：401/403 → `denied`；404/NoSuchKey → `missing`；
  5xx / 网络异常 / 超时 → `upstream`；其它 → `error`。
- **S3** `read_bytes` 保持 `bytes | None` 兼容；新增 `read_object()` 返回
  `(data, kind, detail)`；调用方不得把 `denied`/`upstream` 当 `missing`。
- **S4** `verify_skill_materializable`：`kind ∈ {denied, upstream}` 输出
  `OBS access failed (non-missing)` 文案 + WARNING（带 `obs_denied`/`obs_upstream` 标记）。
- **S5** `skills.py` upload（:1473）与 by-id update（:1741）502 兜底
  `log.error(..., exc_info=True)`，detail 追加脱敏后的
  `obs_error{op,status,kind,errorCode,requestId}`（剔除 AccessKey/SecretKey/Signature/
  securityToken，长度上限）。
- **S6** 新增 `grape_obs_op_failures_total{op,status,kind}` 与
  `grape_obs_op_duration_seconds{op}`（`/metrics` 暴露；失败率分母取 duration 的 `_count`）；
  5 分钟窗口 403/5xx 失败率告警规则落 `deploy/alerts.yml`。
- **S7** mock 403/404/500 回归（日志字段 / 502 body / 门禁三分支）+ 本小时 50 个失败
  请求等价载荷回放（离线等价回放，不外发真实 OBS 请求）。

## Out of Scope

- OBS 桶策略 / AK/SK 轮换 / 主机 NTP 的实际处置（运维子项 O1–O4，已拆 #4414）。
- 重试/熔断策略调参、存储后端替换、历史错误日志回补。
- 附件预上传路由的响应码语义变更（其 500 的可诊断性由 S1 存储层 ERROR 日志承载）。

## Acceptance Criteria

- [ ] mock `putObject` 返回 403：ERROR 日志含 `op/key/status/errorCode/requestId`；
- [ ] 技能上传 502 响应体含脱敏后的 `obs_error`（无 AccessKey/SecretKey/Signature）；
- [ ] 门禁在 OBS 403/5xx 时输出「OBS 访问失败（非缺包）」，不再出现 re-upload；
- [ ] `read_bytes` 兼容，`read_object` 可区分 missing / denied / upstream，缺包判定仅由 404 触发；
- [ ] `/metrics` 可见 `grape_obs_op_failures_total{op,status,kind}`，告警规则 5m 窗口可触发；
- [ ] 50 个等价失败载荷回放：全部产出可诊断字段，门禁不再提示 re-upload；
- [ ] 现有测试全绿。