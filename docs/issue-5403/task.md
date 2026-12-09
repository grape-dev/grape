# Issue #5403 · 任务拆解

- [x] repo_key 校验加前缀归一 + 结构化 bot 记录消歧
- [x] git_repo_api owner 归一（裸 owner 与 provider 前缀等价）
- [x] bot 账号事实解析（mgmt 门面 + 60s 缓存 + fail-open）
- [x] 四类用例：同名属主 / 前缀 / 真实 bot / 组织仓 + 解析失败
- [x] 回归：test_4087 / runtime 定向集
- [x] lint + check-arch

## PR #3229 QA 复审（round 2）

- [x] Required：repo_key 派生覆盖前缀归一（`_repo_key_for`：`_repo_token` 的 ident/rk、
      关联仓能力闸、出站台账 PR 归属），前缀输入不再产出 `gitcode:gitcode:<owner>/<repo>`
- [x] Required：`get_global_bot_account_identity` 两处异常分支补 `log.debug`
      （provider/username，不记 token）——探测失败可归因，fail-open 语义不变
- [x] Optional：新增不桩 `_bot_account_usernames` 的真实解析链路用例
      （桩 `get_global_bot_usernames_for` / `get_global_bot_token_for` / `verify_token`）
- [x] Optional：删除无生产调用方的 `owner_identity` 参数与 id 判据；
      门面在登记名与凭据账号不同名时不再回填对方账号 id
- [x] 门禁：新用例 23 passed；test_4087 仅基线红 1 例（`test_valid_identity_passes_validation`，
      同用例在 9c7eacb7e8 基线树上同样 424≠403）；`make lint` / `check-arch` / `check-openapi` 绿