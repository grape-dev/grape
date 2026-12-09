# git-credential：受控判据仓写通道（Issue #5980）

面向「技能自进化」（如 `device-lifecycle-qa`）与部署维护者：把自进化建议写入独立
**判据仓**时，`grape git` 的凭据从哪来、被拒时怎么排障、有哪些替代路径。

## 1. 端点与凭据形态

`GET /api/repos/{owner}/{repo}/git-credential`（`grape git` 内部调用，进程内注入，
不落盘）支持三种调用者：

| 调用者 | 条件 | 下发凭据 |
|--------|------|---------|
| 会话级 `tk_`（worker） | `repo_session` 能力位 | 任务仓的仓库/用户平台凭据 |
| 接管 `tko_` | 同上 + 接管会话 active | Git 代理地址 + tko_ 本身 |
| 用户级 API Key（`grape_`） | `criteria_repo_write` 能力位 **且** 目标仓在 `GRAPE_CRITERIA_REPOS` 名单 | **该用户自己绑定的平台 PAT** |

Web JWT / internal 不适用于该端点。

## 2. 受控判据仓名单（服务端配置）

```bash
# 逗号或空白分隔；推荐带 provider 前缀；无前缀按 gitcode 解释
GRAPE_CRITERIA_REPOS="gitcode:And-ZJ2/my-grape-skills,github:org/another-criteria-repo"
```

规则（fail-closed）：

- **未配置 = 空名单 = 一律拒绝**；
- **不支持通配符**（`*`、`owner/*` 会被忽略）——长期凭据的写目标必须逐仓登记；
- 名单每次请求现读，改配置不需要重启进程；
- 每次放行都会写 `criteria_repo_git_write` 审计日志（provider / repo_key / user_id / auth_type）。

## 3. 客户端用法

```bash
GRAPE_CLI_MODE=USER GRAPE_API_TOKEN=<grape_ 用户 API Key> \
  grape git ls-remote https://gitcode.com/And-ZJ2/my-grape-skills.git
GRAPE_CLI_MODE=USER GRAPE_API_TOKEN=<grape_ 用户 API Key> \
  grape git push -u origin feat/self-evolve-<ts>
```

前提：该 API Key 所属用户已在个人设置绑定 GitCode（或对应平台）账号 / PAT —— 端点
下发的是**本人 PAT**，平台不会用 bot 身份代签判据仓。

## 4. 被拒时怎么排障（稳定 error_code）

| HTTP | error_code | 含义 / 处理 |
|------|-----------|------------|
| 403 | `CRITERIA_REPO_WRITE_NOT_GRANTED` | 当前凭据类型没有该能力位（JWT / internal / 未知）。用 API Key（`GRAPE_CLI_MODE=USER`） |
| 403 | `CRITERIA_REPO_NOT_ALLOWED` | 目标仓不在 `GRAPE_CRITERIA_REPOS`：维护者逐仓登记，或改用平台 API（§5） |
| 424 | `CRITERIA_REPO_USER_PAT_MISSING` | 名单命中但本人未绑平台账号/PAT：个人设置完成绑定后重试 |
| 502 | `CREDENTIAL_RESOLVE_FAILED` | 用户凭据解析异常（带 `stage=user_token_lookup`），查服务端链路 |

响应体形如：

```json
{"detail": {"code": 403, "error_code": "CRITERIA_REPO_NOT_ALLOWED",
            "message": "目标仓库未登记为受控判据仓……", "repo_key": "gitcode:And-ZJ2/my-grape-skills",
            "capability": "criteria_repo_write", "auth_type": "api_key"}}
```

## 5. 替代沉淀路径（无需 git 写凭据）

平台的技能接口同样接受用户级 API Key，建议作为自进化落库的首选（无需判据仓写权限）：

- `POST /api/skills/upload`（`scope=repo` + `repo=owner/repo` + ZIP）；
- `POST /api/skills/by-id/{skill_id}/update`（同上，更新既有技能）。

两者走 `get_current_user_or_api_key`，API Key 直接可用，不经过 git-credential 端点。

## 6. 已知边界

`grape git` 在凭据注入失败时目前仍会在 stderr 打警告并回落 native git（`grape-cli`
实现）；服务端已保证失败为结构化 `error_code`。CLI 侧「注入失败即显式失败（`exit != 0`）」
的改动属于 `grape-dev/grape-cli` 仓，需在该仓单独提交（见 Issue #5980 实施记录）。