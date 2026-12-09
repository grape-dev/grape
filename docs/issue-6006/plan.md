# Plan: Issue #6006 — VCS(git-repo) 全端点 403 归因与路径 B 凭据修复

> 交付基线：arch-weekly-11-yaw | 对应 Spec：`docs/issue-6006/spec.md`

## 任务类型与复杂度

- 类型：bug（鉴权链路 / 失败层归因）
- 复杂度：中等（跨 api + kernel 两层，纯函数归因 + 一处身份优先级修正；无外部服务集成）
- 判据：改 4 个源文件 + 2 个测试文件，不新增端点、不改 OpenAPI 契约形状。

## 改动分解（原子提交）

1. `feat: #6006` 失败层纯函数与路径 B 身份守卫
   - `src/kernel/credential_errors.py`：`CredentialFailureLayer`（vcs_proxy / token_resolve /
     repo_scope）、`classify_failure_layer(status, text)`、`auth_failure_recovery(layer, provider)`、
     `auth_failure_fields(...)`；`credential_error_detail` 增可选 `failure_layer`（默认空 = 零变更）。
   - `src/kernel/token_resolver.py::get_bot_identity_token`：路径 B 只尝试 `RepoBotToken(bypass)`
     （仓库级 rc 行），不回落 `GlobalBotToken`；`_is_path_b` 异常 fail-open。
2. `feat: #6006` git-repo / git-proxy 接入失败层
   - `src/api/git_repo_api.py`：`_repo_token` 403/424/502 出口补失败层；`_vcs_req` 401/403 追加
     `failure_layer` + `recovery` + 层前缀文案；`_deny_takeover_mutations` 读拒绝/治理拒绝补 `repo_scope`。
   - `src/api/session_repo_scope.py::_deny_detail` 补 `failure_layer=repo_scope`。
   - `src/api/git_proxy.py`：非归档 401/403 透传加 `x-grape-failure-layer` 响应头（body 保持原样）。
3. `test: #6006` 回归用例
   - `tests/api/test_issue_6006_vcs_403_failure_layer.py`：三档失败层 + 裸报文归因 +
     404 零变化 + 作用域/治理拒绝失败层 + 路径 B 取归属者 PAT。
   - `tests/kernel/test_issue_6006_bot_identity_path_b.py`：路径 B 无 rc → 空（不落全局 bot）、
     路径 B + rc → rc bot、路径 A 行为不变。

## 验证命令

```bash
python3 -m pytest tests/api/test_issue_6006_vcs_403_failure_layer.py \
  tests/kernel/test_issue_6006_bot_identity_path_b.py -q
python3 -m pytest tests/api/test_issue_4351_comment_credential_receipt.py \
  tests/api/test_issue_4992_labels_write_403_reasons.py \
  tests/api/test_git_proxy_p0.py tests/api/test_issue_6045_git_proxy_archived.py \
  tests/api/test_issue_3713_dual_entry_credential.py -q
make lint
python3 scripts/check-arch.py
python3 "{{SKILL_DIR}}/scripts/standards_check.py" --files /tmp/f.txt --diff /tmp/f.patch
python3 "{{SKILL_DIR}}/scripts/replay_check.py" --set references/replay-set --checker scripts/standards_check.py
```

## 依赖与顺序

`credential_errors`（纯函数）→ `token_resolver`（身份守卫）→ `git_repo_api`/`session_repo_scope`/
`git_proxy`（消费方）→ 测试。任一步失败不改契约口径，只回退该步。

## 风险控制

- 先跑既有 403 / labels / 代理用例做基线，改动后同集合回归（#4351 / #4992 / #6045 契约锁）。
- 路径 B 语义变更在 PR body 与 Issue 评论显式登记（同一字段语义变化留决策）。