# Plan: Issue #3944 实现方案（模块级）

> 依据 spec.md；四个改动点 + TDD 拆分。

## 改动清单

### 1. `src/kernel/data_scope.py`（新增）
- `data_domain()`: GRAPE_DATA_DOMAIN env > server_base_url host > "default"
- `deployment_id()`: GRAPE_DEPLOYMENT_ID env > engine_host() > "unknown"
- `data_scope()`: {"data_domain","deployment_id"}，读侧单次快照
- R1：server_base_url 经 `src.kernel.ports.tokens` / `src.kernel.config.read_server_config`
  读取，不 import `src.domains.*`（check-arch R1 PASS）

### 2. `src/domains/runtime/issues_center.py`
- 新增 `resolve_issue_card_ids(repo_key, issue_number) -> dict`：
  - 返回 `{"issue_id": 最小id, "duplicate_card_count": 重复行数(len-1), "duplicate_card_ids": 重复行id(不含权威行)}`
  - `ORDER BY id` 稳定口径；无行 → issue_id=None
- `ensure_issue_task` 复用 SELECT 已按 `ORDER BY id LIMIT 1`，与口径一致（无需改动，核对即可）

### 3. `src/domains/runtime/public/__init__.py`
- `issue_id_by_repo_number` SQL 补 `ORDER BY id`（LIMIT 1 语义不变，选取变稳定）
- 兼容 SQL 文本两处定义（1717 SQL 常量 / 2761 兼容层）同步

### 4. `src/domains/runtime/routes/issues.py`
- `_issue_stage_map`: issue 单表查询补 `ORDER BY id`（重复行恒取最小 id 行）
- `get_issue_detail`: 出参加 `data_scope` 字段（含 VCS 兜底分支）
- `get_issue_status`:
  - 404 detail 细分：`{"code":404,"reason":"issue_id_not_found","message","suggestion"}`
  - 命中行后对 tk_ session token 增加 repo scope 校验（与 detail 一致）→ 403 `reason=session_scope_denied`
  - 出参加 `data_scope`

### 5. `help/api/11-issues.md`
- list 节：视图口径说明（平台建档卡片视图、total 边界）
- detail 节：data_scope 出参 + 跨域说明
- status get 节：data_scope 出参 + 404/403 reason 细分

### 6. `tests/runtime/test_issue_3944_cross_session_id_and_404_semantics.py`（新增）
- 跨会话 id 恒定（重复行场景两 token detail 同 id）
- status get 404 reason=issue_id_not_found
- status get 跨仓库 tk_ → 403 reason=session_scope_denied
- data_scope 字段（detail 200 / status get 200 / VCS 兜底分支）
- resolve_issue_card_ids 三态

## TDD 提交拆分

1. `test(#3944): 跨会话 issue_id 恒定性与 404 语义先写失败测试` —— 新测试文件全量
2. `feat(#3944): issue 唯一选取口径 + 作用域标注 + 404 语义细分` —— 实现 2/3/4
3. `docs(#3944): issues API 视图口径与跨域语义说明` —— 5

## 测试 seam 声明

- 公开 HTTP API seam：`GET /api/issues/{owner}/{repo}/{number}`（issues_detail）、`GET /api/issues/{issue_id}/status`（issues_status_get）——两 tk_ 会话视角断言同一 issue_id 与 404/403 reason 结构化字段。
- 内部函数 seam：`resolve_issue_card_ids` 直测三态（唯一/重复/无行）。
