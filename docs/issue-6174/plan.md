# Issue #6174 方案设计

## 分层与单一真源

```
平台卡 workflows_write (configs/platforms/github.json = false)
        │  platform_card.platform_gates_workflow_write(provider)   ← 唯一门禁判定
        ▼
repo_manager ── workflows_probe_supported(provider)              （门禁 + 探测器注册）
             ├─ probe_workflow_token_scopes(provider, token)        （scope 枚举，注册表）
             ├─ repo_requires_workflow_write(repo_key)              （rc 行，默认 false）
             ├─ set_repo_requires_workflow_write(repo_key, bool)
             └─ workflows_capability_for_credential(rk, p, source)  （按实际推送档位三态）
        ▼
branch_guard.decide_workflow_scope_push(p, files, capability, scopes, required)
        │  未声明 required → 未知 advisory（#3386 行为不变）
        │  声明 required   → 未知/缺失 fail-closed，reason=workflow_scope_required
        ▼
repos.get_repo_git_credential ── 回执 workflow_write 三态 + 来源 + required
                              └─ required 且能力非 True → 424 WORKFLOW_SCOPE_REQUIRED
```

## 改动清单

1. `src/domains/runtime/vcs/platform_card.py`
   - 新增 `platform_gates_workflow_write(provider) -> bool`：读卡 `workflows_write`
     （False = 平台默认不具备 workflow 写 → 该平台按凭据 scope 门禁）；无卡/异常 → False
     （fail-open 判门禁，避免 #4301 实测的 89 仓误报）。
2. `src/kernel/credential_errors.py`
   - `CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED`（424）+ 文案；
   - `workflow_scope_required_detail(provider_display, *, capability_source, requirement,
     workflow_files)`：结构化 detail（`code/error_code/capability/capability_source/
     requirement/message/guide/do_not_retry`），换券端点与预检共用。
3. `src/domains/mgmt/user/repo_manager.py`
   - 删除 `_WORKFLOWS_SCOPE_PLATFORMS = frozenset({"github"})`；
     `workflows_probe_supported` 改卡驱动；
   - `_WORKFLOW_SCOPE_PROBES` 注册表 + `probe_workflow_token_scopes(provider, token)`；
   - `repo_requires_workflow_write` / `set_repo_requires_workflow_write`
     （rc 表 `cred_type='requires_workflow_write'`，默认 false，零 DDL）；
   - `workflows_capability_for_credential(repo_key, provider, credential_source)`：
     `bot` → 仓级 rc 位 → 平台级 meta 位；`pat`/`owner_user`/`session_user` → 凭据级位；
     `criteria_user` / 空 → None（未知）。
4. `src/domains/mgmt/public/__init__.py`
   - 跨域端口薄委托：`repo_requires_workflow_write`、`workflow_token_scopes`、
     `workflows_capability_for_credential`、`workflow_gate_active`。
5. `src/domains/runtime/engine/branch_guard.py`
   - `decide_workflow_scope_push(..., required=False)`：
     门禁改卡驱动（删 `provider != "github"`）；`required` 时未知/缺失 →
     `allowed=False, reason="workflow_scope_required", error_code="WORKFLOW_SCOPE_REQUIRED"`；
   - `check_workflow_scope_push` 用端口解析 `required` 与 scope 探测，
     删除 `get_github_token_scopes` 直连。
6. `src/domains/mgmt/routes/repos.py`
   - `get_repo_git_credential(..., request: Request)`：
     读仓库开关 + `X-Grape-Requires-Workflow-Write` 头（任务级声明）；
     required 且能力非 True → 424 `WORKFLOW_SCOPE_REQUIRED`（不下发凭据）；
     回执补 `workflow_write/workflow_write_source/workflow_write_required/
     workflow_capability_key`（tko_ 代理档：`unknown` + `git_proxy`）；
   - `set_repo_bot_token` 体新增可选 `requires_workflow_write`（None=不改），
     与 `workflows_write` 同门径持久化 + 审计。
7. `tests/mgmt/test_issue_6174_workflow_scope_required.py`（新增，见 task.md T7）。
8. `docs/issue-6174/{spec,plan,task}.md`。

## 风险与回滚
- 默认关闭：未声明任务行为不变（#3386/#4301 全量用例回归锁）。
- 新增回执字段只增不改，CLI 旧版本忽略即可。
- 回滚：把 rc 行 `requires_workflow_write` 置 false/删除即恢复；不改凭据、不动数据。
- `platform_gates_workflow_write` 读卡失败 → 不门禁（不误报），坏卡由 Builder 告警承担。