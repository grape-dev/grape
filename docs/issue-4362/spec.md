# Spec: Issue #4362 — finish artifact 服务端权威校验 + run_id 贯穿

> 来源：Issue #4362 正文 + Spec 定稿评论（id 203703829，issue agent 发布）。
> 依赖：#4361 的 generation/lease 字段（同批落地，顺序 #4361 → #4362）。

## 目标

1. finish（`POST /tasks/complete` 自报收尾）由服务端做**权威校验**：按当前节点
   `artifacts` 声明逐项校验产物，缺 required 项返回 409 `artifact_required`
   （body 带 `missing[]`/`required[]`/`node`），与 #4361 的 `stale_run`
   同一字符串 code 命名空间、客户端按 code 分派。
2. `run_id`（uuid4，takeover claim 时服务端生成）贯穿
   agent_tasks → takeover session → events.payload → 执行环境
   （`GRAPE_RUN_ID`/`GRAPE_GENERATION`）→ commit git trailer
   （`Grape-Run-Id`/`Grape-Generation`）→ PR body `<!-- grape:run -->` 块；
   服务端只**回读校验**（缺失键回指 `commit.trailer` / `pr.marker`），不代改。
3. 只读反查：`GET /api/runs/{run_id}`（复用 `_require_repo_access`）+
   CLI `grape runs status --run_id`（CLI 命令随契约在 grape-cli 发布）。

## 设计定稿（对应 Spec 四项待确认）

- **D1 声明 schema**：分组 `{enforce, required[{key,source,desc}], optional[]}`；
  字符串简写归一；未声明/空声明不校验；未知键忽略；未知 source 只 warning；
  同组重复 key 在**场景保存端 400**（create/update/market 保存入口）、
  运行侧对存量脏数据 fail-open（保留首个 + warning）。
- **D2 反查**：`GET /api/runs/{run_id}` 只读；返回 run_id/generation/repo_key/
  issue_number/scene_id/node/status/task_id/takeover_sessions/events/commits/
  pull_requests/created_at；跨仓 403、未命中 404 `run_not_found`。
- **D3 标记格式**：commit 末段 trailer + PR body 尾部 HTML 注释块；解析器
  双路兼容（Grape-Run-Id 前缀行 + 标记块内裸 `run_id:` 行锚定匹配，
  大小写/`[-_]` 不敏感），GitCode 剥离 HTML 注释后纯文本仍命中。
- **D4 校验时机**：只做 finish 闸门；claim/takeover 把 `expected_artifacts`
  塞进 bundle（前置提示不拦截）；外部结论上报不 409、缺项记
  `events.payload.artifacts_missing`；场景 fallback/节点未匹配 fail-open；
  灰度 = `enforce != false` 且客户端版本 ≥ 门槛
  （`GRAPE_ARTIFACT_GATE_VERSION`，默认 0.3.5）才 409，否则缺项降级为响应体
  `artifacts_warnings[]`（老客户端零回归）。

## 范围（In）

- `src/domains/runtime/engine/node_artifacts.py`（新增：声明解析/节点解析/
  校验主体/run 标记解析/闸门评估，纯函数）
- `src/domains/runtime/engine/run_identity.py`（新增：run_id 生成/落库/注入）
- `src/domains/runtime/routes/tasks.py`（finish 闸门 + 外部上报 artifacts_missing
  + `client_version` 字段 + `artifacts_warnings` 响应）
- `src/domains/runtime/routes/runs.py`（新增：只读反查端点）+ `src/api/main.py` 挂载
- `src/domains/runtime/engine/takeover.py`（claim 生成 run_id + env 注入 +
  bundle `expected_artifacts` 前置提示）
- `src/domains/runtime/migrations/agent_run_columns.py`（迁移 202611250012：
  agent_tasks.run_id/generation + takeover_sessions.run_id）+ db_setup 注册
- `src/domains/mgmt/routes/scenes.py`（SceneNodeInput.artifacts 字段 +
  保存端重复 key 400：create/update/market 三入口）
- `deploy_evidence` 降级为 `source=deploy_evidence` 校验器（validate 内复用
  `check_deploy_evidence`，不再按 skill 名判定；未声明时行为不变）
- 测试：`tests/runtime/test_issue_4362_node_artifacts.py`

## 范围（Out）

- grape-cli 侧 `grape runs status` 命令实现（外部仓 grape-cli，随契约发布）
- #4361 的 lease/接管 claim 抢占（`stale_run`）——本单仅共享 generation 语义
- 客户端 trailer/PR 标记写入（客户端随 grape-cli ≥ 0.3.5 发版；服务端灰度门槛
  保证旧客户端零回归）

## 验收对照

- 空产物 coding finish → 409 `artifact_required`，missing[] 精确（闸门 active
  需版本 ≥ 门槛，单测覆盖）；
- 自定义节点按自身 required/optional 校验（无角色硬编码；未匹配 fail-open）；
- PR 反查链路：trailer/marker → run_id → `GET /api/runs/{run_id}` →
  takeover session / event seq（数据落点齐备）；
- 零回归：无声明节点 / 低于门槛客户端 finish 行为不变（仅附加 artifacts_warnings）；
- 单测：声明解析（分组/简写/未知键/空/重复）、pass·missing、灰度降级、
  code 区分、fail-open。
