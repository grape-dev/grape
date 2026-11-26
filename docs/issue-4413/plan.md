# Plan: Issue #4413 — 实现方案

## 模块设计

### 1. `src/domains/runtime/storage/__init__.py`（S1/S2/S3 契约层）

- `StorageError(RuntimeError)` 扩展为结构化异常（构造签名向后兼容：首参仍是 message）：
  `StorageError(msg, *, op="", key="", status=0, error_code="", error_message="",
  request_id="", kind="")`，属性可读；
  `diagnostics() -> {op,status,kind,errorCode,message,requestId}` 为白名单出口。
- 分档唯一口径 `classify_status(status, error_code="") -> kind`：
  401/403 → `denied`；404 / `NoSuchKey` → `missing`；>=500 / 网络异常 → `upstream`；
  其余 → `error`。常量 `OBS_KIND_OK/MISSING/DENIED/UPSTREAM/ERROR`。
- `StorageBackend.read_object(key) -> (bytes | None, kind, detail | None)`：
  OBS 实现走 `getObject` 并返回分类；本地实现 `ok` / `missing`；
  默认实现按 `read_bytes` 结果推导（ok/missing）。
  `read_bytes` 签名与返回不变（`bytes | None`），保证存量调用方零改动。
- `sanitize_error_text(text, limit)`：剔除 `AccessKey/access_key/SecretKey/secret_key/
  Signature/signature/securityToken/x-amz-*` 的 `k=v` 形态并截断长度；纯函数、不抛异常。

### 2. `src/domains/runtime/storage/obs.py`（S1/S2 出口）

- `_emit_error(op, key, resp=None, exc=None) -> StorageError`：
  从 SDK 响应（`status/errorCode/errorMessage/requestId`）+ `x-obs-request-id` 头提取字段，
  分类，`log.error("obs_op_failed op=… key=… status=… errorCode=… errorMessage=… requestId=… kind=…")`，
  `obs_metrics.observe_failure(op, status, kind)`，返回异常对象。
- 每个 op 用 `time.monotonic()` 计时并 `observe_duration(op, secs)`：
  put / put_file / get / get_file / copy / delete / delete_prefix / list / sign。
  写路径抛 `_emit_error(...)`；读路径 `read_bytes` 记 ERROR 后仍 `return None`（兼容），
  `read_object` 返回分类结果不抛。
- `exists()` 改为 `read_object(...)[0] is not None`（语义不变，多一次分类可用于日志）。

### 3. `src/kernel/obs_metrics.py`（S6，新增）

- 与 `src/kernel/gsb/issue_card_metrics.py` 同口径的「可安装收集器」：
  `install(registry)` 幂等注册 `grape_obs_op_failures_total{op,status,kind}`（Counter）与
  `grape_obs_op_duration_seconds{op}`（Histogram）；未安装时 `observe_*` 为 no-op
  （worker 不暴露 `/metrics`）。
- `op` / `kind` 限固定枚举，`status` 归一为 `"0"`（网络异常）或三位码，控制标签基数。
- 在 `src/domains/insight/observability/__init__.py` 注册进主 registry。

### 4. `src/domains/runtime/engine/service.py`（S4）

- `verify_skill_materializable` 改调 `read_object`（不回退 `read_bytes`）：
  - `kind == ok` → 放行；
  - 非 ok 且本地目录完整 → 放行（存储故障不误伤有本地源的技能，保持既有行为）；
  - `kind ∈ {denied, upstream}` → 返回 False + `OBS access failed (non-missing) …` 理由，
    并 `log.warning`、带 `obs_denied` / `obs_upstream` 标记；文案保留 `materialization source`
    关键字供既有排障/告警文本匹配；
  - `kind == missing` → 维持原「源缺失 + re-upload」判定（缺包唯一来源）。
- 返回 `(ok, reason, sid)` 三元组不变，调用方（event_pipeline / scene_precheck）零改动。

### 5. `src/domains/mgmt/routes/skills.py`（S5）

- upload（502 兜底）与 by-id update（502 兜底）：
  `log.error(f"skill upload storage failed: …", exc_info=True)`；
  detail 追加 `obs_error`（脱敏白名单 dict，`StorageError` 才带），
  message 经文末脱敏器处理并截断，不再原样回显 SDK 原文。
- 脱敏器与 payload 通过 `src.domains.runtime.public` 再导出（mgmt 不直连 runtime 内部模块）。

### 6. 告警（S6 值班侧）

- `deploy/alerts.yml` 新增 `GrapeObsOpFailureRateHigh`：
  `sum by (op)(increase(grape_obs_op_failures_total{kind=~"denied|upstream"}[5m])) /
   clamp_min(sum by (op)(increase(grape_obs_op_duration_seconds_count[5m])), 1) > 0.05`，`for: 5m`，
  severity=warning；同时给 `GrapeObsOpDeniedBurst`（纯 403 计数 > 20/5m，critical）与
  `GrapeObsOpDeniedVolumeHigh`（纯 403 计数 > 20/30m，critical）——后者兜底现场「32 分钟
  50 次」的慢速剖面（均摊 5m 仅 7.8 次 < 20，突发规则会漏）。
  计数口径用 `increase` 而非 `rate`（`rate`+`clamp_min(分母,1)` 会把现场剖面压到 2.6%），
  并按 `op` 分组防止 `put` 故障被健康 `get` 稀释。
- 阈值与分母口径写入 `docs/issue-4413/observability.md`；
  `tests/deploy/test_issue_4413_obs_alerts.py` 按现场剖面回放验证触发。

## 测试方案（TDD）

- `tests/runtime/test_issue_4413_obs_diagnostics.py`：
  - `classify_status` 三分档 + `StorageError.diagnostics()` 字段；
  - mock `putObject/getObject/copyObject/deleteObject` 返回 403/404/500/None：
    ERROR 日志含 `obs_op_failed op=… key=… status=… errorCode=… requestId=…`；
    `StorageError` 带 `status/error_code/request_id/kind`；
  - `read_object` 三态 + `read_bytes` 兼容（None 且不抛）；
  - `sanitize_error_text` 剔除 AK/SK/Signature/securityToken 并截断。
- `tests/runtime/test_issue_4413_skill_gate.py`：
  门禁 403 → `OBS access failed` 且不含 `re-upload`；500 → `obs_upstream`；
  404 → 仍走 missing（`re-upload`）；本地目录完整 + 403 → 放行（不误伤）。
- `tests/mgmt/test_issue_4413_skill_upload_502.py`：
  上传合法 zip + storage 抛 403 `StorageError` → 502，body 含 `obs_error{op,status,errorCode,requestId}`，
  且 body 内不出现 `AccessKey/SecretKey/Signature` 原值；by-id update 同理。
- `tests/runtime/test_issue_4413_obs_metrics.py`：
  独立 registry 上 `install` → 失败计数/直方图 `_count` 可见；未安装时 no-op 不抛。
- `tests/runtime/test_issue_4413_replay_50.py`：
  按本小时失败请求形态生成 50 条等价载荷（25 skills upload + 15 by-id update +
  10 attachments pre-upload 路径的 `save_bytes`），逐条走 mock 403 storage，
  断言 50/50 均产出可诊断字段，且无一条门禁文案含 re-upload。

## 风险与缓解

| 风险 | 缓解 |
|---|---|
| `StorageError` 契约变更波及存量 `except StorageError` | 构造签名首参不变；新字段全部 keyword-only 且有默认值 |
| 502 body 带错误码被判信息泄露 | 只回白名单 5 字段 + 脱敏器 + 长度上限 |
| 指标标签基数膨胀 | `op`/`kind` 固定枚举，`status` 归一 |
| 读路径由「静默 None」变 ERROR 刷屏 | 仅在非 2xx/异常时打一条 ERROR，成功路径不动 |