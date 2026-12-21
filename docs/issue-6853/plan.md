# Plan — Issue #6853

## 方案
复用 #4996/#6101/#6471 既有的「目标实现仓」链路，只补齐 Issue 上下文来源与
scope 审计，不新增 DB 列、不改授权策略表。

## 模块改动
1. `src/domains/runtime/engine/target_repo_dispatch.py`
   - `parse_issue_target_repo(text)`：解析 Issue 正文显式字段声明（字段名 +
     分隔符 + 值），支持裸/带 provider 前缀 repo、URL、内联分支；散文提及不算声明。
   - `fetch_issue_body(repo_key, issue_number)`：best-effort 读取正文，进程内
     短 TTL 缓存（`GRAPE_ISSUE_TARGET_CACHE_S`，默认 300s），失败返回空串。
   - `resolve_dispatch_context(..., issue_body="", carried=None)`：场景声明优先，
     未声明时按 carried_context → Issue 正文 → 宿主仓解析目标仓。
2. `src/domains/runtime/pipeline/event_pipeline.py`
   - `_task_linked_repos` / `build_task_env` 把 carried_context 声明传入目标仓解析，
     使 `GRAPE_TARGET_REPO*` 与 `target=true` 条目同源。
3. `src/domains/mgmt/routes/repos.py`
   - `_session_scene_linked_repo_keys` 返回 `{repo_key: 来源}`，成员覆盖任务归属仓、
     场景关联仓、场景目标仓、Issue 声明目标仓；换券仍用同一集合。
   - 换券签发/拒绝日志与 403 诊断带 `scope_members`（成员 + 来源）与 `issued_at`。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| Issue 正文识别口径 | 显式字段行 | 散文里的仓库引用会误判平台级 Issue |
| 声明优先级 | 场景 > carried_context > 正文 | 场景是运营显式配置，单条 Issue 次之 |
| 正文声明的信任边界 | 同 org 或运营白名单 | 正文外部可控，无条件入集合等于扩大授权面 |
| 读取正文失败 | 回退宿主仓 + 降级标记 | 不放宽授权、不阻断派发，但与无声明可区分 |
| 换券热路径正文读超时 | 显式短超时（默认 5s） | 认证路径不因未预热把同步读满 30s |
| scope 审计载体 | 日志 + 403 detail | 不新增表；签发与拒绝都可追溯 |

## 审查修订（QA 两轴复审）
- P1：新增 `_issue_body_target_allowed`——正文声明的目标仓需同 org 或落在
  `GRAPE_ISSUE_TARGET_ALLOWED_ORGS` 白名单；否则忽略并打 `issue_body_repo_untrusted`。
- P2：`fetch_issue_body` 用 `status` 回传读取失败，`resolve_dispatch_context` 返回
  `degraded`，`augment_and_inject_target` 落 `GRAPE_TARGET_REPO_DEGRADED`；失败与
  「无声明」在标记上区分，不再静默回退。
- P3：`resolve_target_repo`（换券热路径）正文读用 `GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S`
  显式短超时。

## 复审修订（第二轮）
- 热路径：`_session_scene_linked_repo_keys` 无 `scene_id` 时直达任务归属仓，不解析
  场景/上下文目标仓（无场景即无其来源）；`fetch_issue_body` 失败进
  `GRAPE_ISSUE_TARGET_FAIL_CACHE_S` 短 TTL 负缓存(默认 60s)，成功（含空正文）按
  `GRAPE_ISSUE_TARGET_CACHE_S` 缓存，换券不逐次付超时、不刷 warning。
- 信任边界：`_issue_body_target_allowed` 同 org 判定要求 provider 与 owner 均一致；
  白名单条目支持 `owner` / `provider:owner`，跨平台同名 owner 不默认信任。
- 默认可运维：白名单收敛到 `get_issue_target_allowed_orgs`（env > `runtime-config.json`
  `issue_target.allowed_orgs` > 默认空；MR !4348 CS8-08 整改后信任预置须由部署
  配置显式下发，Issue 跨 org 内容任务在配置预置后生效）。
- 回归：新增 `test_auth_hot_path_uses_explicit_short_timeout` 断言 `get_issue` 收到
  `GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S`，改回默认超时会被测出。

## 测试
- `tests/runtime/test_issue_6853_implementation_repo_scope.py`：正文声明解析、
  散文不误判、派发解析与场景优先级、换券集合含 Issue 目标仓及来源。
- `tests/api/test_git_credential_authorization.py`：403 诊断暴露成员来源与时点。
- 回归：`test_issue_4393` / `test_issue_6471` / `test_issue_6101` / `test_issue_4996`。
