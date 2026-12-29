# Issue #8148 — 实现方案

1. `src/kernel/scene_custom_env.py`
   - 增加 `enc:` 前缀的 `encrypt_secret_value` / `decrypt_secret_value` / `encrypt_custom_field(s)` / `decrypt_custom_field(s)`。
   - 仅处理 `is_secret=True` 且非空、非占位符（`********`/`#####`）的值；已带 `enc:` 的值不重复加密；解密失败记录告警并返回空串（不下发密文，不修改库中存储值）。
2. `src/domains/mgmt/routes/scenes.py`
   - `update_scene` / `delete_scene`：解析 repo_key 后，在写入前执行仓库读校验与 `_require_scene_repo_write`。
   - `get_advanced_options`：查询前执行 `_require_scene_repo_read`。
   - `save_advanced_options`：在写库前执行仓库读校验与 `_require_scene_repo_write`，并对 custom_fields 加密后写入 `advanced_options`。
   - `reveal_advanced_options_secret`：返回值前解密 `enc:` 密文。
   - `_is_platform_admin_scene_user` 委托共享 `is_platform_admin_user`（含 `is_admin` / `admin_accounts.is_super` 口径）；`_can_write_scene_repo` / `_require_market_scene_owner` 在 `update_market_scene` / `delete_market_scene` 校验创建者、来源仓库写权限或平台管理员。
   - `_merge_preset_custom_fields`：写入前对 custom_fields 加密。
3. `src/domains/runtime/pipeline/event_pipeline.py`
   - `_inject_scene_env` 注入自定义变量前解密 secret 值。
4. 测试
   - 新增 `tests/mgmt/test_issue8148_scene_auth_encryption.py` 覆盖越权 403、密文落库、reveal 解密、存量明文兼容与注入解密。