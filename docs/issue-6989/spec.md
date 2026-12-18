# Spec: Issue #6989 — 仓库级/用户上传技能在运行工作区未物化且 skills search 按名检索不到

> Issue #6989 | 目标分支: dev-zj | 平台级需求（ready）
> 权威需求来源: Issue #6989 [Issue Agent] 📋 Spec Document 评论；本文件记录实现前的代码现状核对与验收口径。

## 1. Objective

- 仓库级（repo）与用户上传（user-uploaded）技能在任务/会话运行工作区实际落盘，物化目录与注入变量指向一致。
- 物化失败时注入变量/结果携带可读降级原因，替代「目录在、内容不在」的静默缺失。
- `skills search` 按名称可命中 repo/user 档技能，鉴权口径与既有读授权一致，不越权。

## 2. 现状核对（dev-zj @ c90a8c4dbd，逐点读码核验）

### 2.1 运行工作区物化（云沙箱侧）

`src/domains/runtime/agents/materializer/skill.py::SkillMaterializer.materialize` 是云沙箱
（`cloud_worker → DefaultMaterializer → SkillMaterializer`）的唯一技能落盘入口，来源只有两个：
`env["SKILL_OBS_URL"]`（claim 现签 URL）与 `task["skill_files"]`。

派发侧对**有 OBS 对象键**的技能只存引用标记而非内容
（`src/domains/runtime/engine/service.py` enqueue：`skill_files = {skill: {"__obs_key__": <对象键>}}`，
注释明确「user/repo 技能主要走此路径」）。而 `SkillMaterializer` 不认识这个标记：

| 现状 | 结果 |
|------|------|
| `_has_skill_files` 把 `{"__obs_key__": k}` 判为「有内容」（dict 非空即 True） | 进入 ② 文本降级分支 |
| ② 把标记当文件内容写盘：`write_file(skill_dir, "<skill>/__obs_key__", "<对象键>")` | 目录里只有一份对象键文本 |
| 写成功计数 `_count > 0` 即判定物化成功 | 上报 `skill_materialized files=1`，不写降级标注 |

即 claim 未签到 URL（storage 不可用、技能被停用导致按名/按 id 都解析不到对象键）时，注入的
`DEVOPS_SKILLS_DIR`/`{{SKILL_DIR}}` 指向一个**没有 SKILL.md 的目录**，且无任何降级说明——
正是本 Issue 报的「仓库级技能在运行工作区未物化」（静默缺失，调用方只能靠 ZIP/skills API 兜底）。

第二条同源缺陷：`_count > 0` 把「部分文件写成功」也当成功。SKILL.md 写失败、references 写成功
时同样报成功，目录依旧无 SKILL.md。

第三条（同一写入循环）：`rel` 直接拼进远端路径，未做相对路径校验（引擎侧
`materialize_skill_files_atomic` 有 `_normalize_rel_path`），载荷里的 `../` 可写出目标目录之外。

### 2.2 引擎侧物化（worker/direct）

`src/domains/runtime/engine/skill_materialize.py` 的 `materialize_skill_with_fallback` 已覆盖
scope（repo/user/official）来源与官方回退，`_apply_baseline_check` 对 repo/user 档只告警不阻断；
`__obs_key__` 标记在 `engine/agent.py` 与 `engine/scheduler.py` 已就地识别并拉 zip。**该侧无缺口**，
本单不改其判定语义。

### 2.3 skills search

`src/domains/mgmt/routes/skills.py::search_skills` 的两条取数句固定 `scope='official'`：
`skill_official_exact`（名称精确）与 `skill_official_all`（关键词池），因此 repo/user 档技能
按名称检索恒不命中。可见性/授权侧已有单一谓词 `_skill_read_access`（repo 档走
`_skill_repo_readable`：上传者本人 / `get_user_repos` 成员 / tk_ 绑定仓库），list 与 by-id 族共用。

## 3. Scope

### In Scope

- `skill.py`：识别 OBS 引用标记；落盘完整性（SKILL.md 必达 + 无写失败）；相对路径校验；
  失败时按 `MaterializeStage.SKILL_MATERIALIZE_FAIL` 语义落可读降级原因（进度日志 + 结果标记 +
  目录内 FALLBACK.md + prompt 提示行）。
- `skill_materialize.py`：把「引用标记拆分」与「降级说明正文」收成单一实现，供物化侧复用。
- `skills.py::search_skills`：取数覆盖 official/repo/user 三档，结果按 `_skill_read_access` 过滤
  （不可读即不返回，避免暴露他仓技能名）。

### Out of Scope

- official 技能的既有物化与检索行为（结果集与顺序对 official 行逐字不变）。
- 技能包上传/市场展示 UI、版本一致性逻辑。
- 引擎侧 worker/direct 物化判定语义（2.2 已覆盖，避免无谓改判）。
- 新的外部检索服务或 LLM 推荐。

## 4. Acceptance Criteria

- [ ] 绑定仓库级技能的任务，其运行工作区技能目录内实际存在对应技能文件，且与注入变量指向一致。
- [ ] 物化失败时注入变量/结果携带可读降级原因（进度 `skill_materialize_fail` + 结果
      `_skill_materialize` + 目录内 FALLBACK.md + prompt Notice）。
- [ ] repo/user 档技能可被 `skills search` 按名称命中；非成员/非本人不返回（鉴权边界）。
- [ ] official 档检索结果与改动前一致。
- [ ] 现有测试通过，新增用例覆盖上述两条链路。

## 5. Risks

| 风险 | 影响 | 处理 |
|------|------|------|
| 检索放宽到 repo/user 档带来越权读 | High | 结果逐行过 `_skill_read_access`（复用 `_skill_repo_readable`），不可读直接不出现在结果里 |
| 全档扫描放大查询量 | Med | 语句只取检索必要列并走 `is_active`/名称谓词；关键词池扫描与既有 list 全量同级 |
| 降级标注字段影响旧调用方 | Low | 新增 `_skill_materialize` 结果键与 FALLBACK.md，prompt 原语义（`{{SKILL_DIR}}` 替换）不变 |

## 6. 检索语句双方言实跑记录（REQ-D17）

`skill_scope_exact` / `skill_scope_all` 在 `_READ_QUERIES`（`%s`，MySQL 运行形态）与
`_ANY_QUERIES`（`?`，SQLite 形态）同名同列同序。两份形态都在真实库上跑过，行集与排序一致：

| 形态 | 库 | `skill_scope_exact`(q=device-lifecycle-qa) | `skill_scope_all` |
|------|----|--------------------------------------------|-------------------|
| `%s` | MariaDB 10.5.29（本地实例，utf8mb4） | `[('device-lifecycle-qa','repo')]` | `coding/official, qa/official, device-lifecycle-qa/repo, my-user-skill/user` |
| `?` | SQLite（同批数据） | `[('device-lifecycle-qa','repo')]` | 同上 |

- `CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END` 与
  `IN ('official','repo','user')` 在两库语义相同，排序键列在两库同名，不存在方言专有函数；
- `is_active` 过滤在 MySQL（TINYINT）与 SQLite（INTEGER）上都按 `=1` 命中，下线行两库同样不返回。
