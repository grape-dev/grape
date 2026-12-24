# Issue #7910 — 自建/私域 GitLab 外链与子组仓库路由修复

Target Branch: arch-weekly-11-yaw

## Objective
自建/私域 GitLab 实例（自定义 provider、私网 http、GitLab 子组多级命名空间）完整可用：仓库外链按平台卡 scheme/host 正确派生；子组仓库工作台与仓库级 HTTP 接口正常访问；出站仓库身份校验使用真实 provider。

## Scope (In)
1. 仓库列表/详情接口返回由平台卡 scheme/host 派生的 web_url（支持私网 http、自定义域名/端口）。
2. 前端外链优先使用 web_url；platformHost 未命中自定义 provider 不回落 gitcode.com、不硬编码 https。
3. 抽象统一子组路由注册 helper，为仓库级 /{owner}/{repo} 路由追加 /{owner:path}/{repo} 变体（dashboard/pipeline/repos/issues/events/scenes/git-repo/git-proxy/agents）。
4. 出站仓库身份校验解析真实 provider（请求上下文、repo_key 参数/头、仓库登记、会话 token），不再默认 gitcode。
5. 回归覆盖自定义实例卡（provider 含连字符）、私网 http 实例、内置平台链接不变、子组路由匹配与 provider 解析。

## Acceptance Criteria
- 自定义实例卡（如 gitlab-imom）私网 http 外链得 http://<host>/<namespace>/<repo>。
- 内置 gitcode/github/gitee/gitlab 链接不变。
- GitLab 子组仓库（owner 含 /）仓库级接口路由匹配多级 owner，不再 404/400 INVALID_REPO_FULL_NAME。
- 出站仓库身份校验使用真实 provider。
- 既有测试通过，新增回归测试覆盖上述场景。
