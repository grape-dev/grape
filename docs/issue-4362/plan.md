# 方案设计：Issue #4362

## 架构

```
场景节点(artifacts 声明)            takeover claim
      │                                 │ ensure_task_run()  ← uuid4，幂等
      ▼                                 ▼
node_artifacts.parse_declaration   agent_tasks.run_id/generation
      │                            takeover_sessions.run_id
finish 闸门 (POST /tasks/complete) events.payload.run_id
  evaluate_finish_gate ──readback──► GRAPE_RUN_ID / GRAPE_GENERATION
      │  active? missing?                │（客户端写 commit trailer / PR 标记块）
      ├─ 409 artifact_required           ▼
      └─ artifacts_warnings[]      服务端回读（/commits?sha=、/pulls/N）
                                     → commit.trailer / pr.marker 回指
                                     ▼
                             GET /api/runs/{run_id}（只读反查）
```

## 关键决策

1. **纯函数闸门核心**（`node_artifacts.py`）：parse/validate/evaluate 均无
   DB/网络依赖，路由层只做 scene 解析 + VCS 回读组装（`_run_gate_readback`），
   单测不依赖 FastAPI 应用。
2. **产物存在性判定**：dict 产物取 `key` 字段直判；字符串产物按启发式
   （PR #N → pr、7-40 位 hex → commit、branch/分支 → branch、decision/部署
   evidence 关键词）。缺 sha 的 "commit" 空话不判存在（权威校验不接受口号）。
3. **回读一致性**：仅当 task 已有 run_id（takeover claim 生成）才做
   trailer/marker 一致性比对；无 run_id 或 VCS 读失败 → warning 跳过
   （fail-open，不硬拒）。回读走仓库 bot token（`get_bot_identity_token` →
   `mod.bot_token` 兜底），不依赖调用方身份。
4. **灰度**：`client_version` 由 body 可选字段上报（旧 CLI 不传 = 旧客户端，
   只警告不 409）；门槛 `GRAPE_ARTIFACT_GATE_VERSION`（默认 0.3.5，off 可关）。
5. **fail-open 面**：场景 None / fallback=true / 节点未匹配 / 声明非法 →
   一律不拦截，warnings 留痕。
6. **run_id 落点**：claim（`_start_takeover`）→ `ensure_task_run`（幂等，先探列
   再 UPDATE）→ `bind_takeover_session` + `merge_event_run_payload`（setdefault，
   不覆盖已有键）；`build_bundle` 内 `inject_run_env` 幂等回填 + bundle 附
   `expected_artifacts`（前置提示不拦截）。
7. **迁移**：注册式 `register_migration`（202611260012，原 202611250001 撞号已 renumber），三列幂等补齐；
   post_check 缺列不盖章；代码读侧全部探列降级（旧库滚动窗口不炸）。
8. **保存端校验**：`strict_check_nodes` 在 create_scene / update_scene /
   create_market_scene / update_market_scene 四个写入口抛 ValueError → 400；
   运行侧同数据只 warning（存量脏数据不拦单）。

## 风险

- GitCode 剥离 PR body HTML 注释 → 纯文本行匹配兜底（双路解析，单测覆盖）。
- #4361 并行改 takeover claim（generation/lease）→ 本单 run_id 注入点
  （`ensure_task_run`/`inject_run_env`）为独立幂等函数，合并冲突面收敛在
  `_start_takeover` 单点。
- `agent_tasks.generation` 与 #4361 语义对齐：#4361 未合入前 generation 由
  run_identity 首生成记 1，#4361 合入后同事务接管。
