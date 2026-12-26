# Issue #8106 实现方案

## 改动点

- `src/domains/mgmt/auth/vault.py`：`put_secret` 使用 `credential_crypto.encrypt` 落库，加密失败拒绝写入；`get_secret` 支持 `expected_owner_id` / `expected_plugin_id` 归属校验，兼容读取存量明文并惰性重封；新增 `verify_handle` 与 `migrate_plaintext_secrets`。
- `src/domains/mgmt/migrations/encrypt_plugin_credential_vault.py`：注册幂等回填迁移 `202612260001`，加密存量明文。
- `src/domains/mgmt/plugin_config/engine.py`：写入路径校验外部 `vault://cred/<ref>` 句柄归属，不匹配抛 `PermissionError`。
- `src/domains/mgmt/routes/plugins.py`：GET/PUT config 统一走配置继承引擎与 `mask_config` 脱敏，PUT 合并既有 overlay。
- `src/domains/mgmt/plugin_runner/adapters.py`：`_child_env` 改为 PATH/LANG/LC_ALL 白名单加隔离 HOME/TMPDIR 与显式 `inject_env`。
- `src/domains/mgmt/plugin_runner/venv.py`：校验 requirements 拒绝 pip 选项与 VCS/URL/本地路径；pip 使用 `--isolated --only-binary=:all:`，子进程使用隔离环境与插件目录 cwd。
- 测试：新增 `tests/mgmt/test_issue_8106_plugin_credential_security.py`，更新存量 vault 明文断言。

## 验证

`python3 -m pytest tests/mgmt/test_issue_8106_plugin_credential_security.py tests/test_issue2423_ov_credential_cells.py`