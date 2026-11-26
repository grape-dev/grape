# Issue #4368 任务拆解

- [x] T1 `credential_crypto.py`：抽出 `_parse_keyring`，生产当前签发 kid 跳过 `dev`，仅 dev 仍拒绝。
- [x] T2 `credential_crypto.py`：新增 `keyring_kids()`、`audit_keyring()`，非法 kid 项与 `GRAPE_REQUIRED_CREDENTIAL_KIDS` 缺失项告警。
- [x] T3 `env_extra_security.py`：解密状态常量 + `decrypt_env_extra_with_status()`，`decrypt_env_extra` 委托保持契约。
- [x] T4 `env_extra_security.py`：解密失败 WARNING 补 `status/task_id/credential_id/host/kid/err`。
- [x] T5 `service.get_task` / 接管详情：输出 `env_extra_error`；worker 调用点补传 `task_id`/`credential_id`。
- [x] T6 `src/api/main.py` / `src/api/grape_server.py`：lifespan 启动自检调用 `audit_keyring()`（非阻断）。
- [x] T7 新增 `tests/runtime/test_issue_4368_env_extra_keyring.py`；回归 2423 / 3770 / 凭据密钥版本化用例。