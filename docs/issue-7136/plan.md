# Issue #7136 · 实施计划

## 步骤
1. `src/domains/mgmt/vcs/owner_identity.py`（新增）：owner/仓库 → 账号事实
   `{id, type, owns_repo, source}`。用 `VcsApiClient`（方言感知）读仓库元数据取 `owner.id`；
   仓库干净 404 时回落 `/users/{owner}`；上游其他异常返回 `None`（fail-open 且可归因）。
2. `src/domains/mgmt/public/__init__.py`：
   - 新增门面 `get_owner_account_identity(provider, owner, repo)`；
   - `get_global_bot_account_identity` 不再由「登记名 == bot 凭据 login」合成 `type=bot/verified=True`，
     改为只产出凭据账号事实（`id` 回落来源显式标注），`type` 只取平台上报值。
3. `src/kernel/repo_key.py`：`_bot_entry_blocks_owner` / `validate_owner_repo` 引入
   `owner_id` 与 `owner_owns_repo` 入参，按账号归属判定——拒绝只认「两侧 id 相等且
   `owns_repo=False`」这一条正向证据；`type` / `verified` 都不参与（平台对普通账号与
   bot 凭据账号同样上报非 bot 类型，`verified` 恒真）。无账号事实不拦截
   （纯字符串名单记录保持 #4087 旧口径——那些调用方没有账号事实输入）。
4. `src/api/git_repo_api.py`：仅在 owner 命中登记 bot 名时解析 owner 账号事实；
   缓存键含 `(provider, owner, repo)` 维度、共用同一条有界缓存；只有 `owns_repo=True`
   用 60s 登记名口径，不可判定与 `owns_repo=False` 用短 TTL（一次上游抖动就能翻转）；
   400 文案区分「该账号名下无此仓」与「owner 段即 bot 账号」两种成因。
5. 测试：新增 #7136 回归用例；更新 #5403 中「登记名同名即拒」的用例（那正是本单回归点）。

## 影响面
- `src/domains/mgmt/vcs/owner_identity.py`（新增，账号事实解析）
- `src/domains/mgmt/public/__init__.py`（门面）
- `src/kernel/repo_key.py`（判据）
- `src/api/git_repo_api.py`（owner 事实缓存 + 400 文案）
- `tests/runtime/test_issue_7136_owner_guard_account_ownership.py`（新增）
- `tests/runtime/test_issue_5403_owner_bot_disambiguation.py`（同名单复现用例改写）

## 验证
- `python3 -m pytest tests/runtime/test_issue_7136_owner_guard_account_ownership.py \
   tests/runtime/test_issue_5403_owner_bot_disambiguation.py tests/runtime/test_issue_4087_repo_identity.py -q`
- `make lint`、`python3 scripts/check-arch.py`
- `scripts/standards_check.py --files/--diff`