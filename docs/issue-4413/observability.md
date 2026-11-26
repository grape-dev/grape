# Issue #4413 — OBS 失败面观测与告警口径

## 指标（`/metrics`，`METRICS_ADDR` 启用时）

| 指标 | 类型 | 标签 | 含义 |
|---|---|---|---|
| `grape_obs_op_failures_total` | Counter | `op`、`status`、`kind` | 每次 OBS 操作非 2xx / 异常 +1 |
| `grape_obs_op_duration_seconds` | Histogram | `op` | 每次 OBS 操作时延；其 `_count` 即该 op 请求总数 |

- `op` 固定枚举：`put / put_file / get / get_file / copy / delete / delete_prefix / list / sign`
  （未登记 → `other`）；
- `kind` 固定枚举（与 `storage.classify_storage_status` 同口径）：
  `denied`(401/403) / `missing`(404,NoSuchKey) / `upstream`(5xx,超时,网络,status=0) / `error`；
- `status` 归一为三位码；无 HTTP 响应（网络/超时）→ `"0"`。

实现：`src/kernel/obs_metrics.py`（可安装收集器，未安装时 no-op）；
注册：`src/domains/insight/observability/__init__.py`；埋点：`src/domains/runtime/storage/obs.py`
（每个 op 计时 + 失败计数，唯一出口 `ObsStorage._emit_error`）。

## 失败率口径（5 分钟窗口）

```
sum by (op) (increase(grape_obs_op_failures_total{kind=~"denied|upstream"}[5m]))
/
clamp_min(sum by (op) (increase(grape_obs_op_duration_seconds_count[5m])), 1)
```

分母用 duration 的 `_count` 而非额外 total 计数器：每个 op 无论成败都计时，
`_count` 天然等于该窗口请求数，避免「成功计数器」与「失败计数器」双源漂移。

用 `increase`（窗口内增量）而非 `rate`（每秒速率）：现场剖面 32 分钟 50 次失败
均摊仅 ≈0.026 次/秒，`rate` + `clamp_min(分母,1)` 会把分母抬到 1 后算得 ≈2.6% < 5%，
规则静默空转。按 `op` 分组避免 `put` 故障被健康 `get` 流量稀释（现场技能写 100% 失败，
全局聚合会被读流量摊薄到 5% 以下）。

## 告警规则（`deploy/alerts.yml`）

| 告警 | 表达式 | for | severity | 判据 |
|---|---|---|---|---|
| `GrapeObsOpFailureRateHigh` | `sum by (op)(increase(...{kind=~"denied\|upstream"}[5m])) / clamp_min(sum by (op)(increase(..._count[5m])),1)` > 0.05 | 5m | warning | 偶发单点之上、正常重试之下 |
| `GrapeObsOpDeniedBurst` | `sum by (op,status)(increase(...{kind="denied"}[5m]))` > 20 | 5m | critical | 401/403 突发（凭据/策略/时钟面） |
| `GrapeObsOpDeniedVolumeHigh` | `sum by (op,status)(increase(...{kind="denied"}[30m]))` > 20 | 5m | critical | denied 绝对量兜底（慢速持续拒绝） |

阈值依据：2026-11-25 17:31–18:03 现场 32 分钟内 50 次技能上传/更新 502、
4 次附件预上传 500、52 次门禁阻断，失败率≈100%；取证到位后按一周噪声调参。
现场 denied 均摊到 5 分钟仅 ≈7.8 次 < 20，故 `GrapeObsOpDeniedBurst` 单独会漏报；
`GrapeObsOpDeniedVolumeHigh` 用 30m 绝对量兜底（50 × 30/32 ≈ 46.9 > 20）。
`tests/deploy/test_issue_4413_obs_alerts.py` 按该剖面回放，验证两条规则确实触发。

## 日志口径（ERROR，`obs_op_failed`）

```
obs_op_failed op=<put|get|...> key=<object key> status=<code|0> kind=<denied|missing|upstream|error>
               errorCode=<OBS code|-> errorMessage=<脱敏后> requestId=<x-obs-request-id|->
```

- `missing`(404) 降为 DEBUG：存在性探针的常态返回，ERROR 留给定性失败；
- 502（技能上传/更新）响应体：`detail.obs_error = {op,status,kind,errorCode,requestId,message}`，
  `message` 与日志文本均过脱敏器（`AccessKey/SecretKey/Signature/securityToken/x-amz-*` → `***`），
  长度上限 300，**不含对象键**（避免回显内部路径）；
- 技能门禁文案：`materialization source unavailable: OBS access failed (non-missing, obs_denied|obs_upstream ...)`
  → 不含 re-upload 指引；缺包（404）仍保留原文案。

## 排障对照（同类故障再现时的 30 秒判定）

| 观测 | 结论 | 动作 |
|---|---|---|
| `kind=denied status=403` 多机同时 | AK/SK 轮换/桶策略/签名 | 用 `requestId` 对 OBS 侧日志；查 #4414 O1/O2 |
| `kind=denied status=403` + `RequestTimeSkewed` | 主机时钟偏移 | 查 #4414 O3（阈值 ±15min） |
| `kind=upstream status=5xx/0` | OBS 端点/网络 | 查出口网络与 OBS 健康 |
| `kind=missing status=404` | 真的缺包 | 才允许 re-upload |

## 验证命令

```bash
python3 -m pytest -q tests/runtime/test_issue_4413_obs_diagnostics.py \
    tests/runtime/test_issue_4413_obs_metrics.py \
    tests/runtime/test_issue_4413_skill_gate.py \
    tests/runtime/test_issue_4413_replay_50.py \
    tests/mgmt/test_issue_4413_skill_upload_502.py
python3 -c "import yaml;yaml.safe_load(open('deploy/alerts.yml'))"   # YAML 语法
# promtool check rules deploy/alerts.yml   # 有 promtool 的环境执行
```