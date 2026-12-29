# Issue #6713 方案设计（Spec v3）

## 后端

- `settings._resolve_cred_org_id(scope, repo_keys, current_org)`：创建/`PUT /scope`/全量替换
  共用的兼容归属 resolver。repo scope 取默认仓所属组织（个人空间/未归属为 `''` 哨兵），
  user scope 保留当前组织语义；该值只作展示，不参与授权。
- `settings._assert_caller_owns_repos(user, repo_keys)`：
  可见集合取 `user_db.get_user_repos`（与「可打开仓库」同口径，含 is_join=0 行）；托管判定
  一次批量查询 `managed_repo_keys_lookup`（失败仅告警放行，可见性 403 仍在）。仓库可跨项目/
  跨组织，403 只保留无权限与未托管两条。三入口共用。
- `settings._make_visible_credential_fn`：`repo_filter` 非空时先要求仓库在绑定集合内，
  再要求「本人」或「仓库在 `user_repos`」。
- `runtime.public._cred_visibility_where`：`repo_key`/`owner_id` 分支加 `scope='repo'`。
- `settings._order_repo_keys_by_primary`：显式主仓 → 原主仓（仍在集合）→ 排序首个。
  三个写入口按此重排集合首位后落绑定表。org 归一统一走 `settings._org_key`
  （`kernel.org_scope.normalize_org_id` 单一来源）。
- `runtime.public.set_credential_repos`：主仓变化时同步 `runtime_credentials` 与
  `agent_runtimes` 的 `repo_key/owner_id`，避免引擎指向已解绑仓库。
- `GET /runtime-credentials/repo-options`：取用户全部已加入托管仓库，按各仓 org 跨项目分组
  （个人空间 `org_id=''` 一组），`cid` 标注已绑定；`org_id/project_id` 仅视图过滤。

## 前端

- `RepoPicker.vue`：项目下拉（视图筛选）、搜索、全选/清空、checkbox 多选、显式默认仓库 radio、
  chips 增删；数据来自 repo-options。选中/去重/默认仓/回显/解绑一律以 `repo_key`
  （含平台前缀）为标识，展示用 `full_name`；候选内同名仓跨平台并存时展示退到 `repo_key`，
  否则两行无法区分、提交的裸名会被 `_resolve_repo_key` 解析到另一个平台。
- 凭据列表、`/agents` 卡片读口、`PUT /scope`、`PUT /repos` 统一返回带前缀的
  `repo_key`/`repo_keys`——同一字段在读写两侧格式一致，前端回填不用再猜平台。
- 接入创建凭据、scope 切换、沙箱凭据表单、凭据卡片「添加绑定仓库」四个入口；
  提交 payload 增加 `primary_repo_key`，不再有自由文本。
- 项目下拉默认「全部项目」，仓库按组织分组跨项目同列；切换项目只改变视图，不丢弃已选仓库。
- 无可用仓库时 repo scope 置灰（`repoAvailable`），只保留个人 scope；探测与候选同参（`org_id=&project_id=`），不按当前组织收窄。

## 数据兼容

`grape_t_runtime_credential_repos` 仍是授权/派发事实源；`runtime_credentials.repo_key/owner_id`
保留为兼容主仓列。存量单仓凭据无绑定行时，`credential_repo_keys` 仍按主仓返回单元素集合。
存量绑定可能只有裸名：选择器在候选唯一命中时归一为带前缀 key，命中多个平台时保持原值，
不替用户猜平台。