# Issue #5237 · 运行时凭据「仓库」作用域支持多仓绑定

- Target branch: `arch-weekly-11-yaw`（流水线运行时工作分支；Spec 原稿未标注分支，里程碑描述里的 weekly-13 表述作废）
- 需求的四要素：对象=运行时凭据（`runtime_credentials`）的 `repo` 作用域；诉求=同一条凭据绑定多个仓库；约束=授权边界不外扩；价值=多仓项目免重复建凭据

## 1. 背景与问题

用户提供若干机器（worker），希望同一台机器在多个仓库的流水线中复用。当前三种作用域都不满足：

| 作用域 | 当前行为 | 用户痛点 |
|--------|---------|---------|
| `global` | 全平台任何任务可用 | 非本项目人员也能用，爆炸半径过大 |
| `repo` | 仅绑定单个仓库（`owner_id` / `repo_key` 单值） | 多仓项目需为每个仓库各建一条凭据，机器要装多份 worker |
| `user` | 仅本人可用 | 同项目其他成员的流水线用不了该机器 |

## 2. 需求

`repo` 作用域凭据支持绑定 **多个仓库**（同一项目/组织内的仓库集合）：

1. 创建/编辑凭据时，`scope=repo` 可选多个仓库；
2. 凭据详情展示已绑定仓库列表，支持增删，变更后立即生效；
3. 该凭据在其任一已绑定仓库的流水线/引擎派发中可被解析使用；
4. 授权边界 = **绑定仓库 ∪ 项目成员**，不退化为全局可见：未绑定仓库、非项目成员不可用；
5. `global` / `user` / `repo` 三种作用域的既有语义保持兼容，存量单仓凭据无感迁移。

## 3. 设计语义（关键取舍）

- **绑定集合为授权事实源**：新表 `grape_t_runtime_credential_repos(credential_id, repo_key)` 保存完整绑定集合（唯一约束 `(credential_id, repo_key)`）。`runtime_credentials.repo_key` / `owner_id` 保留为**主仓库**（集合首个），继续供引擎注册（`agent_runtimes.repo_key`）、场景同步等单值消费方使用——不改造这些下游行为。
- **有效集合** = 绑定表行 ∪ {`repo_key`/`owner_id` 主仓库}。存量单仓行无需回填也能等价工作（防御性双读），回填只保证集合读侧口径统一、可按仓反查。
- **授权判定集合化**：`repo` 作用域的可见性/可派发判定由「单值相等」改为「绑定集合与用户可见仓库集合有交集」，四个判定点同源：
  1. `runtime.public._cred_visibility_where`（insight 设备曲线 / 凭据 id 可见集）
  2. `mgmt.routes.settings._make_visible_credential_fn`（引擎/设备列表）
  3. `runtime.engine.engine_select`（repo 作用域引擎候选）
  4. `runtime.routes.runtime` 引擎注册的派生属性同步（主仓库口径不变）
- **不变式**：`scope` 不是 `repo` 时绑定集合必须为空；集合变更时主仓库同步为集合首个，避免单值消费方看到陈旧仓库。

## 4. 范围外（Out of Scope）

- 跨项目 / 跨组织共享（绑定仓库仍限调用方可见仓库）；
- 单凭据仓库数量上限；
- `global` / `user` 作用域语义变更（含管理台发放口子）；
- 绑定变更后的引擎重注册行为重构（`agent_runtimes.repo_key` 仍随主仓库）。

## 5. Acceptance Criteria

- [ ] `scope=repo` 创建凭据时可一次提交多个仓库，保存后详情返回完整绑定列表
- [ ] 凭据详情可对绑定仓库增删，变更后写库并立即生效（列表/派发同源）
- [ ] 多仓凭据在其任一已绑定仓库的引擎候选与流水线中被正常解析使用
- [ ] 未绑定仓库、非项目成员无法使用该凭据（授权边界回归用例）
- [ ] `global` / `user` / `repo` 三作用域行为兼容；存量单仓凭据无需人工干预即等价工作
- [ ] 现有相关测试通过，并新增多仓绑定/授权边界/存量回填用例

## 6. 风险与缓解

| 风险 | 缓解 |
|------|------|
| 存量单仓凭据迁移丢绑定 | 盖章迁移 `INSERT OR IGNORE` 回填 + 集合读侧对主仓库双读（回填未跑也正确） |
| 授权集合化引入越界（未绑定仓可用） | 四个判定点统一「集合有交集」谓词 + 越界回归用例（绑定 A 的凭据在 B 不可见/不可派发） |
| 派发链路回归（引擎选不中或被别的仓抢） | `engine_select` 候选集加绑定集合分支回归用例，保持空 repo 的既有兜底语义 |
| 新装库/存量库 schema 漂移 | `schema_ddl` 与 `_NEW_TABLES`（新装）+ 注册式迁移带 `post_check` 对账 |

## 7. 数据模型

```sql
CREATE TABLE IF NOT EXISTS grape_t_runtime_credential_repos (
    id            VARCHAR(64) PRIMARY KEY,
    credential_id INTEGER NOT NULL,
    repo_key      TEXT    NOT NULL,
    seq           INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    DEFAULT (datetime('now')),
    UNIQUE (credential_id, repo_key)
)
```

索引 `(repo_key)` 支撑「按仓反查可用凭据」，`(credential_id)` 支撑详情列表。

## 8. Pending decisions

- `_BACKFILL_BATCH_SIZE`（存量回填单批行数，默认不分批——一次性处理全部候选；env `GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH` 可覆盖）：<undecided: 是否需要固定批大小待内存/锁时长实测，当前不预设值>。
- `_BACKFILL_BATCH_SIZE`（存量回填单批行数，默认 200；env `GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH` 可覆盖）：<undecided: 需要回填批大小的内存/锁时长实测>。
