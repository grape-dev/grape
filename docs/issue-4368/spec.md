# Issue #4368 需求文档：env_extra 解密失败（kid=dev）的可定位、可分辨与写侧收口

## 目标

消除「写侧签发内置 `dev` 信封、读侧密钥环不含 `dev` → 任务 env 按空处理且只有一条无上下文 WARNING」的故障形态，使该问题在**写入侧被拒绝**、在**启动期可见**、在**读侧可定位且可与「未配置」区分**。

存量 `kid=dev` 行的一次性重加密迁移归 [#4367](https://gitcode.com/grape-dev/grape/issues/4367)（P1，同根源）统一处置，本单不重复实现 backfill。

## 现状

- `src/domains/mgmt/auth/credential_crypto.py` `_load_keys`：密钥环无有效项时不 latch；生产环境仅当密钥集合**恰好等于** `{"dev"}` 才拒绝。配置里同时含 `dev` 与真实密钥且 `dev` 排在首位时，当前签发 kid 仍可能是 `dev`。
- `src/domains/runtime/engine/env_extra_security.py` `decrypt_env_extra`：解不开时只打一条不含 `task_id/host/kid/credential_id` 的 WARNING 后返回 `{}`，与「本来未配置」无法区分。
- 生产 Loki 2026-11-25 13:00–14:00：该 WARNING 27 条（example-master-001=9、example-master-002=18）。

## 期望行为

1. **写侧收口**：生产环境（`security.json env=production`）签发密钥永不选择内置 `dev`；仅 `dev` 时保持现有拒绝语义。配置同时含 `dev` 与真实 kid 时，当前签发 kid 选择第一个**非 dev** 项（`dev` 仍保留在密钥环中用于解历史信封）。
2. **启动自检**：新增 `audit_keyring()`，启动期打印当前密钥环 kids/current/has_dev；配置中无法解析的 kid 逐项告警；通过 `GRAPE_REQUIRED_CREDENTIAL_KIDS`（逗号分隔，可选）声明跨进程统一的历史 kid 集合，缺失项以 WARNING 列出，不再静默。
3. **读侧可分辨**：`decrypt_env_extra_with_status()` 返回 `(env, status)`，`status` 取值 `""` / `ENV_EXTRA_NOT_CONFIGURED` / `ENV_EXTRA_KEY_UNKNOWN` / `ENV_EXTRA_DECRYPT_FAILED` / `ENV_EXTRA_CRYPTO_UNAVAILABLE` / `ENV_EXTRA_PLAINTEXT_INVALID`；`GET /tasks/{id}/detail`（任务详情）与 `GET /issues/takeover-context`（接管详情）两个入口均新增 `env_extra_error`（成功/未配置不出现），前端可辨识。
4. **告警可定位**：解密失败 WARNING 携带 `status / task_id / credential_id / host / kid / err`，不输出密文或明文。其中 `host` 为当前读进程身份（`engine_host()`）；旧信封不记录写入方 host，写入方定位由「生产禁发 dev + 启动自检」前置拦截承担。
5. `decrypt_env_extra` 既有返回契约不变（仅返回 dict），老调用点零改动。

## 验收

- [ ] 生产 + `credential_keys` 含 `dev` 与真实 kid（dev 在前）→ `encrypt()` 产出的 kid 不是 `dev`；仅 dev 仍拒绝。
- [ ] `audit_keyring()` 对非法 kid 项与 `GRAPE_REQUIRED_CREDENTIAL_KIDS` 缺失项均打 WARNING 并返回 `missing`/`invalid` 列表。
- [ ] `decrypt_env_extra_with_status()`：空值 → `ENV_EXTRA_NOT_CONFIGURED`；未知 kid 信封 → `ENV_EXTRA_KEY_UNKNOWN`；损坏密文 → `ENV_EXTRA_DECRYPT_FAILED`；缺 cryptography 库 → `ENV_EXTRA_CRYPTO_UNAVAILABLE`；非 JSON 明文行 → `ENV_EXTRA_PLAINTEXT_INVALID`；正常信封 → `""`。
- [ ] 未知 kid 的 WARNING 文本包含 `task_id`、`host`、`kid`、`credential_id` 字段。
- [ ] `service.get_task` 读到坏信封时 `env_extra == {}` 且 `env_extra_error == ENV_EXTRA_KEY_UNKNOWN`；`GET /tasks/{id}/detail` 同样透出该字段。
- [ ] 存量迁移不在本单范围（由 #4367 承接）。