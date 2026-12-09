# Issue #5237 · 实现方案（plan）

## 1. 分层改动清单

| 层 | 文件 | 改动 |
|----|------|------|
| 持久层 DDL | `src/domains/runtime/schema_ddl.py` | 新增 `_RUNTIME_CREDENTIAL_REPOS_DDL`（仅建表，索引随盖章迁移下发），并入域表清单 |
| 建表（新装） | `src/api/db_setup.py` | `_NEW_TABLES` 追加 `grape_t_runtime_credential_repos` |
| 迁移（存量） | `src/api/db_setup.py` + `src/domains/runtime/...` 迁移函数 | 盖章迁移 `202612100001`：建表 + 索引 + 存量 `scope='repo'` 行回填 + `post_check` |
| 运行域原语 | `src/domains/runtime/public/__init__.py` | `credential_repo_keys` / `credential_repo_map` / `set_credential_repos`；`list_runtime_credentials` 带 `repo_keys`；`_cred_visibility_where` 集合化 |
| mgmt API | `src/domains/mgmt/routes/settings.py` | `RuntimeCredBody.repo_keys`、`CredScopeBody.repo_keys`；创建/切换作用域写绑定集合；新增 `PUT /runtime-credentials/{cid}/repos`；列表/`_build_cred_map` 带 `repo_keys`；`_make_visible_credential_fn` 接收集合 |
| mgmt API（其它消费方） | `src/domains/mgmt/routes/autopilot.py` | 同步可见性闭包新签名 |
| 派发解析 | `src/domains/runtime/engine/engine_select.py` | repo 作用域候选：`owner_id IN (...)` 扩展为「主仓库命中 ∪ 绑定集合命中」 |
| 前端 | `src/api/frontend/app/src/views/RuntimesView.vue` | 创建表单/作用域切换多仓输入；设备卡片展示绑定列表；增删绑定调用新端点 |

## 2. 关键实现要点

### 2.1 绑定集合读写（runtime public）

```python
def credential_repo_keys(credential_id: int) -> list[str]      # 单凭据集合（已剥前缀前的原始 repo_key）
def credential_repo_map() -> dict[int, list[str]]              # 全量集合（一次查询，避免 N+1）
def set_credential_repos(credential_id: int, repo_keys) -> list[str]
```

`set_credential_repos` 语义：
1. 归一（strip / 去空 / 去重 / 保序）；
2. 删除该凭据全部旧行，插入新行（唯一键幂等）；
3. `scope='repo'` 且集合非空 → 同步 `runtime_credentials.repo_key`、`owner_id` 为主仓库（集合首个），使单值消费方（引擎注册/场景同步）与集合一致；
4. 集合为空且原 `scope='repo'` → 保留原主仓库，不把凭据变成「无主仓库」（避免派发断链）。

### 2.2 授权谓词集合化

`_cred_visibility_where(org_id, personal_org, uname, repo_keys)` 的 repo 分支由：

```sql
(scope='repo' AND owner_id IN (<keys>))
```

改为：

```sql
(scope='repo' AND (owner_id IN (<keys>)
                   OR id IN (SELECT credential_id FROM grape_t_runtime_credential_repos
                             WHERE repo_key IN (<keys>))))
```

- 空 `repo_keys` 时保持原语义（不返回全部仓库级凭据）；
- 表不存在（迁移未跑）时该分支降级：保留 `owner_id IN (...)` 单值判定——迁移属启动期必经，且存量单仓行凭主仓库仍等价工作。

`_make_visible_credential_fn` 增加 `crepo_keys` 参数：
- `repo_filter` 非空 → 集合包含当前仓库即允许；
- `repo_filter` 为空 → owner 本人直接允许，否则集合与 `user_repos` 有交集即允许；
- 集合为空回退单值 `owner_id` / `repo_key`（行为不变）。

### 2.3 引擎派发候选（engine_select）

repo 分支 SQL 增加：

```sql
rc.owner_id IN (<ph>) OR rc.id IN (SELECT credential_id FROM grape_t_runtime_credential_repos
                                   WHERE repo_key IN (<ph2>))
```

占位符与参数同源构造（沿用 `repo_key_in_params` 的 D75 纪律），空 repo 分支既有「只按用户加入的仓」兜底保持不动。

### 2.4 API

- `POST /settings/runtime-credentials`：接受 `repo_keys: string[]`（与 `repo_key` 并存，后者为兼容单值；两者同时给时取并集，集合首个为主仓库）；`scope=repo` 时集合为空 → 400。
- `PUT /settings/runtime-credentials/{cid}/scope`：接受 `repo_keys`，切换为 repo 时写入集合并同步主仓库。
- `PUT /settings/runtime-credentials/{cid}/repos`（新增）：仅 owner、仅 active、仅 `scope=repo`；请求 `{repo_keys: string[]}` 全量替换，响应返回生效后的集合与主仓库。
- `GET /settings/runtime-credentials`：每行返回 `repo_keys`（已剥前缀）供前端展示与增删。

### 2.5 前端

- 创建表单与作用域切换：`scope=repo` 时输入多仓（逗号/换行分隔），提交 `repo_keys` 数组；
- 设备卡片：`repo` 行展示绑定仓库列表；
- 详情（existing 设备卡片操作区）：每个绑定仓一个删除按钮 + 输入框新增，调用 `PUT /runtime-credentials/{cid}/repos` 后刷新列表。

## 3. 测试计划

新增 `tests/runtime/test_issue_5237_credential_multi_repo.py`：

| 用例 | 断言 |
|------|------|
| 绑定集合读写 | `set_credential_repos` 幂等、去重、主仓库同步为首个 |
| 存量回填 | 迁移函数对 `scope='repo'` 单仓行补一行绑定；重复执行幂等 |
| 授权边界（mgmt 闭包） | 绑定 {A,B} 的凭据：A/B 成员可见，C 仓库不可见；非成员不可见 |
| 授权边界（runtime 可见性 SQL） | `credential_ids_visible(repo_keys=["B"])` 含该凭据，`["C"]` 不含 |
| 引擎派发候选 | `scope='repo'` 凭据绑 A、B，`repo=B` 时引擎进候选 |
| 三作用域兼容 | `global` / `user` / 单仓 `repo` 行为与既有测试一致 |

回归：`tests/runtime/test_issue_277_repo_isolation.py`、`test_issue_371_scope_change_visibility.py`、`test_engine_select.py`、`test_public_require_credential_dep.py`。

## 4. 迁移与取号

- 原 PR 取号 `202611280004`；合并进 integrate/batch2 时该号已被 issue4913 run-id-registry 占用（同号异名会被台账判已执行而永久跳过）。目标线 `202612090002` 已归 Issue #4555 `issue4555-attachments-column`，故 #5237 取 `202612100001`（> 目标线最大号 `202612090002`，亦 > 已发布基线 max `202612060001`）。
- `register_migration(version="202612100001", name="credential-multi-repo-bindings", kind="safe", fn=..., domains=("runtime",), post_check=...)` 字面量登记（AGENTS §7）。