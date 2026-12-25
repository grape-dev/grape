# Spec: Issue #3944 — 跨 runtime issue_id 互相 404：稳定唯一解析 + 作用域标注 + 可区分 404 语义

> Coding Agent 开发规格（对齐 Issue Spec 评论 203108850）

## 需求理解

- 同一 `(repo_key, issue_number)` 在**同一数据域内**必须解析到唯一内部 `issue_id`；如存在重复行，需有稳定选取口径与暴露机制。
- `issues detail` / `issues status get` 返回体补数据域/部署作用域字段（`domain` / `deployment`），`issues list` 说明「平台建档卡片视图」口径。
- `issues status get --issue_id` 的 404 细分：id 不存在 / id 属其它数据域 / 无权限（结构化 `reason` 可编程判定），向后兼容保留 404 状态码路径。
- 验收：两会话对同一 Issue 返回同一 issue_id；跨域 id 返回可区分错误；重复记录可检测（`issue_id_by_repo_number` 唯一选取）；docs 说明 list 视图口径；现有测试全绿 + 新增用例。

## 现状分析（代码事实）

1. **写入路径已幂等收敛**：`ensure_issue_task`（src/domains/runtime/issues_center.py:395）按 `(repo_key, issue_number)` 先 SELECT 后 INSERT，幂等复用已有卡。历史重复多来自旧版本遗留（2026-10-06 修复前仅复用 active/processing），需要**读侧稳定选取**兜底。
2. **读侧多入口无稳定口径**：
   - `issue_id_by_repo_number`（src/domains/runtime/public/__init__.py:1717）`SELECT id FROM issue WHERE repo_key=%s AND issue_number=%s LIMIT 1`——无 ORDER BY，重复行时取哪条不确定（SQLite 通常取最小 rowid，但不保证）。
   - `_issue_stage_map`（routes/issues.py:268）读 `issue` 单表**全量行**构建 `number → stage` map，重复行时 dict 后写覆盖先写，detail 的 `issue_id`（stage.internal_id）取最后遍历到的一行，同样不稳定。
3. **404 语义现状**：`get_issue_status`（routes/issues.py:717）对不存在的 id 返回裸 404 `{"code":404,"message":"需求不存在"}`，不区分 id 不存在 / 跨域 / 无权限。
4. **作用域现状**：detail / status get 返回体无任何 deployment/domain 标识；两套独立部署（grape-dev / grape-dev.topxtopx.com）的 id 天然互不可见，调用方无从判定。

## 方案设计

### 改动一：唯一选取口径（读侧稳定解析）

统一函数 `resolve_issue_card_ids(repo_key, issue_number)`（放 issues_center.py，runtime 域）：
- 查询 `SELECT id FROM issue WHERE repo_key=? AND issue_number=? ORDER BY id` 取全部行。
- 唯一行 → 返回该 id；多行 → 按**稳定口径 `ORDER BY id`（最小 id 优先）**选取，并**暴露**诊断字段：`duplicate_card_count` = 除权威（最小 id）行外的重复行数（`len(rows)-1`），`duplicate_card_ids` = 重复行 id（`rows[1:]`，不含权威行，`len == count`）。
- 全仓读点（event_pipeline `resolve_issue_card_id`、routes.tasks `_resolve_issue_task_id`、`issue_id_by_repo_number`、`_issue_stage_map`）统一复用最小 id 口径：
  1. `issue_id_by_repo_number`（public 层）补 `ORDER BY id`，且 %s/? 双栈共享单源 SQL 常量；
  2. `_issue_stage_map` 的 issue 表查询已有 repo_keys 优先级 + id 升序稳定顺序；
  3. `event_pipeline.resolve_issue_card_id` 与 `routes.tasks._resolve_issue_task_id` 直接复用 `resolve_issue_card_ids`（消除无 ORDER BY 与 `ORDER BY id DESC` 两种相反口径）。

### 改动二：detail / status get 返回体补作用域字段

新增 `src/kernel/data_scope.py`：
```python
def data_domain() -> str       # GRAPE_DATA_DOMAIN env > meta.server_base_url 提取 host > "default"
def deployment_id() -> str     # GRAPE_DEPLOYMENT_ID env > engine_host() > "unknown"
def data_scope() -> dict       # {"data_domain": ..., "deployment_id": ...}
```
- `issues_detail` 出参加 `data_scope` 字段；`issues_status_get` 出参加 `data_scope` 字段。
- VCS 兜底分支（source=vcs，无内部卡片）同样带 `data_scope`（当前域标识）。

### 改动三：status get 404 语义细分（向后兼容）

`get_issue_status` 缺行时改为结构化 404：
- `reason=issue_id_not_found`：id 在当前数据域不存在（原语义，向后兼容路径——仍 404）。
- detail 保留原 `code=404` / `message="需求不存在"`（逐字向后兼容），增量附结构化 `issue_id`、`suggestion`（「该 id 可能来自其它数据域/部署：优先用 issues detail --owner/--repo/--number 重新解析本域 id」）。
- 权限不足分支：复用 `_enforce_session_repo_scope` 作为唯一作用域判定（与 detail 同口径）；行 repo_key 经 `to_repo_key` + `repo_key_candidates` 归一为跨平台候选集（裸键/带前缀差异不再误 403）；文案不回显仓库标识，附 `reason=session_scope_denied`，与「id 不存在」的 404 可区分。

### 改动四：docs 说明 list 视图口径

`help/api/11-issues.md`：
- `GET /api/issues/{owner}/{repo}` 节补「视图口径」段：平台建档卡片视图（issue 表），非 VCS 全量；`total` 为过滤后建档集合数；无建档的 VCS Issue 不出现（可经 detail 的 VCS 兜底自动补建）。
- `GET /{issue_id}/status` 节补 `data_scope` 出参、404 reason 细分说明。
- `GET /{owner}/{repo}/{number}` 节补 `data_scope` 出参与跨域说明。

### 测试计划（TDD）

新增 `tests/runtime/test_issue_3944_cross_session_id_and_404_semantics.py`：

1. **跨会话 id 恒定性（红→绿）**：
   - 同一 `(repo_key, issue_number)` 插入**重复行**（模拟 runtime A/B 域外重复）→ 两个 tk_ 会话（不同 session token，同 repo）各自 `issues detail` → 断言返回**同一 issue_id**（最小 id）。
2. **status get 404 语义细分**：
   - 不存在 id → 404 `reason=issue_id_not_found` + suggestion。
   - 存在 id + tk_ 会话 repo_key 与行 repo_key 不匹配 → 403 `reason=session_scope_denied`（区分于 404）。
3. **作用域字段**：
   - detail / status get 200 出参含 `data_scope.data_domain` / `data_scope.deployment_id`（测试内设 `GRAPE_DATA_DOMAIN`/`GRAPE_DEPLOYMENT_ID` env）。
   - VCS 兜底分支（mock fetch_issue_via_vcs）出参含 `data_scope`。
4. **唯一选取口径**：
   - `resolve_issue_card_ids` 单行/多行/无行三态：唯一 id / 最小 id + duplicate 字段 / 空。
5. **回归**：现有测试套件（test_issue_667_detail_fallback、test_3055_issue_ident_hardening、test_issue_2072_issue_number_int 等）全绿。

## 任务拆解

| # | 任务 | 提交 |
|---|------|------|
| 1 | 红：新增 3944 测试（跨会话恒定性 + 404 细分 + 作用域字段），当前实现下失败 | `test(#3944)` |
| 2 | 绿：data_scope 模块 + 唯一选取口径（ORDER BY id）+ detail/status get 作用域字段 + 404 细分 | `feat(#3944)` |
| 3 | docs：11-issues.md 视图口径 + 语义说明 | `docs(#3944)` |

## 风险与缓解

- **历史重复行去重收敛**（Spec 风险 High）：本次只做读侧稳定选取 + 暴露机制，不直接删数据；去重迁移交后续发布流程（sre 协同）——符合「先只读核验与备份」约束。
- **向后兼容**：404/403 状态码与原路径保留，仅细化 detail 字段；既有调用方读 `code/message` 不受影响。
- **`ORDER BY id` 口径**：最小 id = 最早建档行，语义稳定且可解释（「首次建档」为权威行）。

## Open Questions

- 无阻塞项；生产库重复行实际排查（GROUP BY 只读核验）属 sre/运维动作，代码侧已提供暴露机制（duplicate_card_count）。
