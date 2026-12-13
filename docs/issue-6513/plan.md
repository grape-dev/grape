# Plan: Issue #6513

## 变更

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/service.py` | 新增 `apply_synced_session_token`，claim 轮换后把有效 token 回填进返回的任务 env |
| `src/domains/runtime/engine/agent.py` | worker 建树对齐后，inspector 复用既有 `sync_env_anchor_logged` 把 env 锚点同步到 live head |
| `src/domains/runtime/engine/repogit.py` | 交付对齐结果携带 `live_verified` 与 `sha_source`，区分执行时 pulls.get 核验 / 注入锚点 / origin 分支 tip |
| `src/domains/runtime/engine/review_anchor.py` | 仅执行时 pulls.get 核验成功才写 `GRAPE_REVIEW_HEAD_SHA_SOURCE=pulls.get:head.sha` 与 `GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT`；其余按来源如实标注或保留旧值 |
| `src/api/a2a_dispatch.py` | 派发写入 head 时携带解析时点 |
| `src/domains/runtime/pipeline/event_pipeline.py` | 注入 head 时写入取值时点 |
| `src/kernel/prompt_builder.py` | QA prompt 说明取值时点语义 |

## 语义

- token 回填只在新 token 非空时进行；同步失败保持原快照，避免误删可能有效的凭据。
- head 同步只在 `delivery_info.aligned=True` 时进行，未对齐不写，避免 env 声称的 sha
  与工作区实际不一致。
- head 来源按实际解析路径标注：执行时 pulls.get 核验成功才标权威来源并刷新时点；
  pulls get 失败沿用的注入锚点保留旧值/旧来源/旧时点；非 PR inspector 的
  origin/<branch> tip 按该来源标注，不伪称 `pulls.get:head.sha`。

## 测试

`tests/runtime/test_issue_6513_dispatch_env.py`：

- 走 `claim` 主路径：轮换出的新 token 回填 claim 响应 env；空 token 不改动。
- `sync_env_anchor` 仅在 `live_verified` 时覆盖为权威来源并写时点；未核验沿用注入
  锚点时保留旧值/来源/时点；origin 分支 tip 写自身来源；未对齐的 delivery 不写 env。
