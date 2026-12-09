# Issue #5403 · 实施计划

## 步骤
1. `repo_key.validate_owner_repo`：加前缀归一与结构化 bot 记录消歧（`_bot_entry_blocks_owner`）。
   判据只到「登记名 vs bot 凭据账号」，不引入 owner 账号 id（出站路径取不到 owner 账号事实，
   无调用方的 id 参数会被删掉）。
2. `git_repo_api` 的 repo_key 派生（`_repo_key_for`）：owner 先 `_strip_owner_prefix` 再拼
   `provider:owner/repo`，覆盖 `_repo_token` 的 ident/rk、`_capability_guard`（关联仓能力）、
   `_pr_origin_task`（出站台账归属/自合闸门）——前缀输入不得产出 `gitcode:gitcode:<owner>/<repo>`。
3. `git_repo_api` bot 身份解析：owner 命中登记名才探测；60s 名单/身份缓存；失败 fail-open。
4. `mgmt.public.get_global_bot_account_identity`：平台 `/user` 核实登记名与 bot 凭据账号一致，
   输出 username/id/type/verified（登记名与凭据账号不同名时不回填对方账号 id）；两处异常分支
   留 `log.debug`（只记 provider/username，不记 token）。
5. 测试：同名属主（裸/前缀）、前缀输入 ident/rk 无双重前缀、真实 bot、非 bot 类型、解析失败
   （含日志留痕）、不桩 `_bot_account_usernames` 的真实解析链路、组织仓回归。

## 影响面
- `src/kernel/repo_key.py`（校验判据）
- `src/api/git_repo_api.py`（owner 归一 + repo_key 派生 + bot 身份解析）
- `src/domains/mgmt/public/__init__.py`（bot 账号事实门面）
- `tests/runtime/test_issue_5403_owner_bot_disambiguation.py`（新增）

## 验证
- `python3 -m pytest tests/runtime/test_issue_4087_repo_identity.py tests/runtime/test_issue_5403_owner_bot_disambiguation.py -q`
- `make lint`、`python3 scripts/check-arch.py`