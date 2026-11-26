# Task: Issue #4413 — 任务拆解

| # | 任务 | 产出 | 依赖 | 验收 |
|---|---|---|---|---|
| T1 | 存储层错误契约：`StorageError` 字段 + `classify_status` + `read_object` + 脱敏器 | `src/domains/runtime/storage/__init__.py` | — | 单测覆盖 denied/missing/upstream 分类与兼容签名 |
| T2 | OBS 后端统一失败出口（结构化 ERROR 日志 + 时延/失败指标） | `src/domains/runtime/storage/obs.py` | T1 | mock 403/404/500 日志字段齐全 |
| T3 | 指标收集器与 `/metrics` 注册 | `src/kernel/obs_metrics.py`、`src/domains/insight/observability/__init__.py` | — | 独立 registry 可见 `grape_obs_op_failures_total` |
| T4 | 技能门禁故障/缺包分流 | `src/domains/runtime/engine/service.py` | T1 | 403/500 不出 re-upload；404 仍判缺包 |
| T5 | 技能上传/更新 502 兜底 ERROR 日志 + 脱敏诊断 body | `src/domains/mgmt/routes/skills.py` | T1 | 502 body 含 `obs_error`，无凭据原值 |
| T6 | 5 分钟失败率告警规则 | `deploy/alerts.yml`、`docs/issue-4413/observability.md` | T3 | `promtool check rules` 通过 |
| T7 | 回归测试 + 50 载荷等价回放 | `tests/runtime/test_issue_4413_*.py`、`tests/mgmt/test_issue_4413_skill_upload_502.py` | T1–T5 | 全部通过；回放 50/50 有诊断字段 |
| T8 | 自审查 + 门禁（pytest / make lint / check-arch） | — | T1–T7 | 全绿 |

## 交付顺序

T1 → T2（S1–S3 可诊断性）→ T4（门禁分流）→ T5（502 响应体）→ T3/T6（指标告警）→ T7/T8。

## 明确不做

- 不修改附件预上传路由的状态码语义（500 的可诊断性由 T2 的存储层 ERROR 日志承载）。
- 不动 OBS 侧桶策略/凭据/NTP（#4414 运维核查）。
- 不引入重试/熔断调参。