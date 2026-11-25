# Issue #4368 方案设计：凭据密钥环自检 + 读侧解密失败分层

## 影响面

| 文件 | 改动 |
|---|---|
| `src/domains/mgmt/auth/credential_crypto.py` | 抽出 `_parse_keyring`；生产环境当前签发 kid 跳过 `dev`（latch 后也会改选）；新增 `audit_keyring()` / `startup_audit()`；非法项告警不回显原始配置 |
| `src/domains/runtime/engine/env_extra_security.py` | 新增状态常量与 `decrypt_env_extra_with_status()`；`decrypt_env_extra` 委托；WARNING 补 `status/task_id/credential_id/host/kid`；坏明文行独立原因码 |
| `src/domains/runtime/engine/service.py` | `get_task` 走带状态解密，坏信封写 `env_extra_error`；credential_id 仅失败时反查 |
| `src/domains/runtime/routes/runtime.py` | 任务详情 / 接管详情均返回 `env_extra_error` |
| `src/domains/runtime/engine/agent.py`、`cloud_worker.py` 等调用点 | 传入 `task_id`/`credential_id`，让 worker 侧 WARNING 可定位 |
| `src/api/main.py`、`src/api/grape_server.py` | lifespan 单点调用 `startup_audit()`（非阻断） |
| `.env.example`、`help/developer/06-security-and-engine.md` | 补 `GRAPE_REQUIRED_CREDENTIAL_KIDS` 与「4 主控 + worker 同一 kid 集合」说明 |

## 关键设计决策

1. **不新建配置体系**：历史 kid 集合复用可选环境变量 `GRAPE_REQUIRED_CREDENTIAL_KIDS`；未设置时只做「非法项 + 当前环」自检，保持现有部署零配置可上线。
2. **不改变信封格式**：旧 `enc:v1:{kid}:{nonce}:{ct}` 不变，避免已落库行不可解；写入方 host 无法从旧信封回溯，故用「生产禁发 dev + 启动自检」前置消除新增。
3. **读侧状态与规范码分层**：新增状态码只在 runtime 环境变量域内使用，不复用 VCS 凭据的 `CredentialErrorCode`（语义不同：这是任务 env 信封，不是仓库 token）。
4. **存量迁移不在本单**：#4367 已覆盖 `env_extra` 存量 `dev` 信封重加密，本单只做代码侧收口与可观测性，避免双 PR 同文件冲突。
5. **失败不阻断**：启动自检与读侧状态返回都不改变任务执行语义（仍按空 env 继续），只提升可见性；生产写侧拒绝 `dev` 属 fail-closed（凭据不允许静默降级）。

## 测试策略

新增 `tests/runtime/test_issue_4368_env_extra_keyring.py`：

- `audit_keyring`：非法 kid 项 / `GRAPE_REQUIRED_CREDENTIAL_KIDS` 缺失项 → `missing`/`invalid` 且 WARNING（caplog）。
- 生产当前签发 kid：含 dev+real 时选 real；仅 dev 抛 RuntimeError。
- `decrypt_env_extra_with_status`：空 / 正常 / 未知 kid / 损坏密文四态。
- 告警字段：`task_id` / `host` / `kid` / `credential_id` 均在文本中。
- `service.get_task`：坏信封 → `env_extra == {}` 且 `env_extra_error == ENV_EXTRA_KEY_UNKNOWN`。

回归：`tests/test_issue2423_env_extra_crypto.py`、`tests/runtime/test_issue_3770_env_extra_plaintext.py`、`tests/kernel/test_credential_key_version_scenarios.py`。

## 风险与回滚

- 生产「当前签发 kid 跳过 dev」只在配置同时含真实 kid 时改变选择；仅 dev 的旧行为（拒绝）不变。
- `env_extra_error` 为新增出参字段，纯增量，不破坏既有契约。
- 回滚：还原上述文件即可，无数据迁移、无 DB schema 变更。