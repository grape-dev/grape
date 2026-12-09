# Plan: Issue #6383 — pulls update 会话 token 权限口径对齐

> Target Branch: `arch-weekly-11-yaw` | 前置：#6025（tk_ 受限写通道已落地）

## 改动面

| 文件 | 改动 |
|------|------|
| `src/api/auth_caps.py` | 新增单点常量 `SESSION_TOKEN_SCOPE_DENIED = "session_token_scope_denied"` |
| `src/api/git_repo_api.py` | 字段面常量归一（可写面 / 用户级字段）；契约 description 与 `x-session-token-write-fields` 由常量生成；`allow_cross_issue` 独立 403；PR 归属 403；越权码统一 |
| `tests/api/test_issue_6383_pulls_update_scope_contract.py` | 新增：契约/help 同源漂移断言 + 放行/拒绝矩阵 |
| `tests/api/test_issue_6025_session_pull_update.py` | 断言随统一码更新 |
| `tests/api/test_issue_4992_labels_write_403_reasons.py` | 断言随统一码更新 |
| `docs/issue-6025/spec.md` | 标注错误码被 #6383 取代（避免文档与运行时再次分叉） |

## 步骤

1. **契约派生**：把字段面常量提到 `update_pull` 守卫区，新增
   `_pulls_update_description()`；路由 `description` 与
   `openapi_extra["x-session-token-write-fields"]` 都从它取。
2. **字段裁决**：`state`（已有）与 `allow_cross_issue`（新增）各走专用 403 分支；
   `_agent_pull_denied_fields` 的允许集只含「白名单 + 已被专用分支裁决的字段」。
3. **归属判定**：新增 `_agent_pull_foreign_denied(...)`，在 `_release_guard_reject` 之后、
   上游 PATCH 之前判定：关联 Issue 含本任务 Issue / 台账来源任务 = 本会话 /
   head 分支 = `feat/issue-{n}`，任一成立即放行；三者都不成立且上游详情可读 → 403。
4. **错误码**：四处会话越权拒绝（state / 未知字段 / allow_cross_issue / 归属）与
   路由级拒绝的 `reason` 全部取 `auth_caps.SESSION_TOKEN_SCOPE_DENIED`。
5. **测试**：RED→GREEN。契约用例断言 description/扩展 == 运行时字段表；矩阵用例走真实
   守卫链（只 stub 上游 IO 与凭据解析），断言放行侧零差异、拒绝侧零上游写。

## 验证

```bash
python -m pytest tests/api/test_issue_6383_pulls_update_scope_contract.py -q
python -m pytest tests/api/test_issue_6025_session_pull_update.py tests/api/test_issue_4992_labels_write_403_reasons.py -q
python -m pytest tests/api tests/runtime -q
python -m pytest tests -q          # 分域基线：api / runtime 全量
```

## 失效条件

- 若上游平台不再返回 PR head 分支或 PR 关联 Issue，则归属判定退化为「台账来源任务」单一信号
  （本任务 PR 若建 PR 入账也失败，将无法自助更正描述，需人工）。
- 若 CLI 侧改为按 `x-token-scope` 过滤字段而非渲染 description，则本契约说明需同步到 CLI 侧消费；
  服务端仍以 `x-session-token-write-fields` 提供机器可读事实。