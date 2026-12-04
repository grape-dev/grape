# Plan：Issue #5980 实施拆解

## 阶段 1 · 能力矩阵（ADR-2 单一事实源）

1. `src/api/auth_caps.py`
   - 能力位 `CRITERIA_REPO_WRITE = "criteria_repo_write"`：仅 `API_KEY: True`，其余 False；
   - `_DENY` 同步补位（未知类型 fail-closed）；
   - 动作 scope `REPO_CRITERIA_WRITE = "repo:criteria_write"` 登记给 API Key；
   - `criteria_repo_write_denial(user, repo_key)`：能力位 ∧ 名单 → 稳定拒绝码。
2. `tests/test_auth_caps.py`
   - `ALL_CAPS` 补新位（矩阵形状用例自动覆盖）；
   - 新增「仅 API Key 具备」「两层与关系」「scope 登记」三组用例。

## 阶段 2 · 判据仓名单（kernel）

1. 新增 `src/kernel/criteria_repo.py`
   - `ENV_CRITERIA_REPOS`；解析（逗号/空白、`provider:owner/repo`、无前缀默认 gitcode）；
   - 通配符/非法项丢弃；每次现读 env（不缓存）；
   - `is_criteria_repo()`（`same_repo_key` 归一）；
   - `provider_for_bare_repo()`（唯一 provider 反解，重名返回空）。
   - 不 import `src.api.*`（check-arch R2）——能力位判定留在 `auth_caps`。

## 阶段 3 · 端点与错误分层

1. `src/kernel/credential_errors.py`
   - `CRITERIA_REPO_WRITE_NOT_GRANTED`(403) / `CRITERIA_REPO_NOT_ALLOWED`(403) /
     `CRITERIA_REPO_USER_PAT_MISSING`(424)，含可行动文案与状态映射。
2. `src/domains/mgmt/routes/repos.py`
   - `_repo_platform_token`：无 `repo_session` 不再直接 403，交
     `_criteria_repo_platform_token`（能力位 + 名单 + 用户 PAT + 审计）；
   - `_repo_provider`：API Key 无会话 repo_key 时按名单反解 provider；
   - `_bare_owner_repo_from_path()`；
   - git-credential 端点：bot 失效记忆闸豁免判据仓通道（下发的是用户 PAT）；
     响应新增 `criteria_repo` 回执字段；端点 description 更新。
   - 下发用户 PAT 而非仓库 bot（署名/审计归属正确）。

## 阶段 4 · 测试

- `tests/mgmt/test_issue_5980_criteria_repo_credential.py`（新增）：正向、名单未命中、
  JWT 拒绝、PAT 缺失 424、通配符不生效、大小写归一、provider 反解、with_source 标记。
- `tests/mgmt/test_issue_3620_takeover_git_credential.py`：非 repo_session 用例断言改为
  稳定 error_code（契约随 #5980 变更）。

## 阶段 5 · 文档

- `docs/issue-5980/spec.md` / `plan.md` / `task.md`；
- `docs/git-credential-criteria-repo.md`：端点限制、配置格式、替代沉淀路径（平台 API）。

## 验证命令

```bash
python3 -m pytest tests/test_auth_caps.py \
  tests/mgmt/test_issue_5980_criteria_repo_credential.py \
  tests/mgmt/test_issue_3620_takeover_git_credential.py -q
python3 -m pytest tests/mgmt/test_issue_1063_git_credential_observability.py \
  tests/mgmt/test_issue_3589_bot_token_invalid.py \
  tests/api/test_git_credential_token_plane.py -q
make lint && python3 scripts/check-arch.py
```

## 风险与对策

| 风险 | 对策 |
|------|------|
| API Key 长期凭据被放大为「可写任意仓」 | 名单逐仓登记 + 无通配符 + 审计日志 + 只给 git-credential 端点（不放开 REPO_SESSION） |
| 同名仓多平台 → 拿错平台 PAT | `provider_for_bare_repo` 仅在唯一匹配时才反解，重名要求显式 `provider:` 前缀 |
| 判据仓 bot 失效影响用户通道 | bot 失效记忆闸按能力位豁免（用户 PAT 与 bot 健康无关） |
| CLI 仍回落 native git | 服务端提供稳定 `error_code`（CLI 侧修法见 spec §7，独立仓库 PR） |