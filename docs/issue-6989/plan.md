# Plan: Issue #6989 — 运行工作区 repo/user 技能物化 + skills search 覆盖 scope

> Issue #6989 | 配套: spec.md / task.md | 目标分支: dev-zj

## 1. 实施顺序（原子提交）

### Step 1 — 技能来源语义收口（`engine/skill_materialize.py`）

- 新增 `OBS_REF_KEY = "__obs_key__"` 与 `split_obs_reference(files) -> (content, key)`：
  一个技能的 files 拆成「可落盘内容」与「OBS 引用键」。引用标记不是文件，落盘只会写出
  没有 SKILL.md 的目录。
- 新增 `skill_fallback_notice_text(skill_name, reason, stage, skill_dir)`：FALLBACK.md 正文
  单一来源；`write_skill_fallback` 改为调用它（正文逐字不变）。
- 不改 `materialize_skill_with_fallback` / `_apply_baseline_check` 的判定语义。

### Step 2 — 云沙箱物化对齐（`agents/materializer/skill.py`）

- `materialize` 用 `split_obs_reference` 解析 `skill_files`：标记单独取出，不再当内容。
- 有 OBS 引用但无 `SKILL_OBS_URL`（claim 未签 URL）→ 降级：进度 `SKILL_MATERIALIZE_FAIL`、
  目录内 `FALLBACK.md`（经 sink 写）、prompt 追加 `[Skill Materialization Notice]`、
  结果键 `task["_skill_materialize"]`，不再写出对象键文本后报成功。
- 内容落盘按技能完整性判定：所有条目写成功且含 SKILL.md 才算物化成功；有写失败/缺 SKILL.md
  → 同一降级路径（不吞成 files=N 成功）。
- 写入前 `_normalize_rel_path` 校验技能名与相对路径（与引擎侧同源），非法路径按失败计入降级原因。
- 保持既有硬失败语义：提供了 OBS URL、下载失败、且无任何内容源 → 仍抛 `SkillMaterializeError`。
- 无来源且有绑定技能名（沙箱镜像可能自带官方技能）→ 只记进度/日志留痕，不写 FALLBACK、不加 prompt 噪声。

### Step 3 — 检索覆盖 scope（`mgmt/routes/skills.py::search_skills`）

- 命名查询新增（`_ANY_QUERIES` 可移植版 + `_READ_QUERIES` `%s` 版，同名键）：
  - `skill_scope_exact`：`is_active=1 AND (skill_name=? OR display_name=?) AND scope IN ('official','repo','user')`，
    排序 `official → repo → user`，再按 `skill_name`。
  - `skill_scope_all`：三档全池，排序 `official → repo → user`，再按 `agent_type, skill_name`
    （official 行相对顺序与旧 `skill_official_all` 一致）。
  - 列：`id, skill_name, display_name, description, agent_type, category_id, scope, owner_id, created_by`
    （`created_by` 随行取回，供 `_skill_repo_readable` 判上传者档，避免逐行回查）。
- `search_skills` 两条分支（本域 `read_all_any` / 跨域 lib `read_all`）都换新查询名，
  结果逐行过 `_skill_read_access(scope, owner_id, skill_id, user, created_by=..., ctx=...)`，
  不可读行直接丢弃；`ctx` 每请求构建一次。
- 响应字段与匹配算法（精确 → 关键词 → 命中数排序）不变；official 原有行为逐字保留。

### Step 4 — 测试

- `tests/runtime/test_issue_6989_skill_scope_materialize.py`
  - 引用标记 + 无 URL：不写 `__obs_key__` 文本、写 FALLBACK.md、prompt 带 Notice、
    `_skill_materialize.status=degraded`、进度含 `skill_materialize_fail`。
  - 引用标记 + 有 URL：走 upload_skill（既有路径不回归）。
  - 内容完整：全部落盘、无 Notice（既有行为）。
  - 内容部分写失败：不报成功，走降级（缺 SKILL.md 场景）。
  - 非法相对路径：拒绝写入并计入降级原因。
- `tests/api/test_issue_6989_skills_search_scope.py`
  - repo 档技能：tk_（绑定仓库）按名称精确命中；无关 JWT 用户不返回。
  - user 档技能：本人命中；他人不返回。
  - official 档：命中与排序不变。

## 2. 验证方式

```bash
python3 -m pytest tests/runtime/test_issue_6989_skill_scope_materialize.py \
  tests/api/test_issue_6989_skills_search_scope.py -q
python3 -m pytest tests/api/test_issue_4018_skills_auth_predicate_and_contract.py \
  tests/runtime/test_issue_5452_asset_decoupling.py tests/runtime/test_issue179_skills.py -q
python3 scripts/check_lib_query_names.py src tests   # 跨域查询名闭包
make lint                                            # 项目 lint
```

## 3. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 检索鉴权位置 | SQL 里拼授权谓词 / 取候选后过既有谓词 | 取候选后过 `_skill_read_access` | 上传者档（`created_by`）与 tk_ 会话档无法用单条 SQL 表达；复用单一谓词避免第二套授权实现 |
| 标记 + 无 URL 的处置 | 抛错中断 / 降级标注继续 | 降级标注继续 | 目录可回退到镜像自带技能与 `grape skills detail` 取回；中断会让可自愈场景变任务失败 |
| 部分落盘 | 计成功 / 计失败 | 计失败 | 「有目录无 SKILL.md」正是本单要消除的静默缺失 |
| 降级说明正文 | 各处再写一份 / 收成单一函数 | `skill_fallback_notice_text` | FALLBACK.md 与 prompt Notice 引用同一原因文本，避免口径分裂 |
