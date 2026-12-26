# Issue #8106 插件凭据链路安全加固

## Objective

修复插件体系凭据链路四类安全缺陷，恢复凭据零副本、执行期按需注入的安全模型：

1. `CredentialVault` 静态加密与存量迁移，`get_secret` 校验 owner/plugin 归属。
2. `/api/plugins/{name}/config` 写入统一经 `ConfigInheritanceEngine.set_layer_overlay`，读写脱敏，外部句柄校验归属。
3. `plugin_runner` 子进程环境改为最小白名单加显式注入，不继承宿主平台密钥。
4. 插件 venv 依赖安装收紧为二进制包并禁止 extra-index/VCS，隔离执行。

## Acceptance

- Vault 写入后数据库 `secret` 列为密文；归属不匹配调用 `get_secret` 返回 `None`。
- PUT/GET config 不落明文、不回显明文；提交他人句柄返回 400/403。
- `_child_env` 输出不含平台密钥与数据库密码类变量。
- pip 安装使用 `--only-binary=:all:`、禁止 extra-index/VCS 并在隔离环境执行。