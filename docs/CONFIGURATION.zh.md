# 平台配置参考

本页四组配置：**执行引擎与模型**（运行前提）、**对外基址**、**OAuth 应用凭据**、**机器人凭据**（后三组为平台对外配置，Human / Agent 共用）。

## 执行引擎与模型

引擎 CLI 在 **Grape 服务所在机器**上执行任务；若你的安装 Agent 本身是受支持的引擎且与服务同机，通常已满足。

模型在**引擎侧**配置（如 `opencode.json`、`codearts_cli.json`、`config.yaml`，或引擎自带的登录鉴权），Grape 不代为管理。

```bash
npm install -g opencode       # 基于 Node.js（参考引擎）
# 或
pip install codearts-cli      # 基于 Python
```

## 对外配置（Human / Agent 共用）

本地体验可跳过。人用 WebUI 托管仓库、以第三方账号登录，与 Agent 托管仓库、接入飞书，需要的是同一组配置；三项均在 gitignore 中。

**1. 对外基址** —— `configs/server-config.json`（本地体验可跳过）

```bash
cp configs/server-config.example.json configs/server-config.json
```

```jsonc
{
  "server_base_url": "https://<your-domain>",
  "webhook_url": "https://<your-domain>/webhook/gitcode"
}
```

上线到生产时这一项为必配；托管仓库与第三方登录会提前用到它。本地单机体验不用配：服务会回落到 `http://localhost:3000`，而你就是从这台机器访问，没有任何回调问题。一旦要给他人访问或启用 OAuth 登录，就必须配 —— 否则 OAuth 回调指向本机，GitCode/GitHub 无法回访，登录与托管都会失败。启动日志与 `GET /api/health` 会显式给出 `server_base_url_configured=false` 告警。

**2. OAuth 应用凭据（可选）** —— `configs/oauth-providers.json`

```bash
cp configs/oauth-providers.example.json configs/oauth-providers.json
```

```jsonc
{
  "gitcode": {
    "client_id": "<你的 GitCode OAuth App Client ID>",
    "client_secret": "<你的 GitCode OAuth App Client Secret>",
    "redirect_uri": "https://<your-domain>/api/auth/callback/gitcode",
    "auth_url": "https://gitcode.com/oauth/authorize",
    "token_url": "https://gitcode.com/oauth/token",
    "user_url": "https://gitcode.com/api/v5/user",
    "scope": "all"
  },
  "github": {
    "client_id": "<你的 GitHub OAuth App Client ID>",
    "client_secret": "<你的 GitHub OAuth App Client Secret>",
    "redirect_uri": "https://<your-domain>/api/auth/callback/github",
    "auth_url": "https://github.com/login/oauth/authorize",
    "token_url": "https://github.com/login/oauth/access_token",
    "user_url": "https://api.github.com/user",
    "scope": "read:user user:email repo workflow admin:repo_hook"
  }
}
```

该文件只是首启时的**种子**：启动时幂等导入数据库，运行时一律从 DB 读取，**DB 才是权威源** —— 之后在管理台「配置中心 → 平台凭据」修改，改文件不会覆盖已有值。`redirect_uri` 必须与 OAuth App 登记的回调地址完全一致；凭据写错或字段留空会让 `/api/auth/login/{provider}` 返回 400 `not_configured`。（`configs/global-bot-token.json` 中的旧 OAuth 字段仍兼容读取，新部署请用 `oauth-providers.json`。）

**不配这一项会怎样？** 只失去"用 GitCode / GitHub 账号登录"和托管仓库的能力，本地账号登录、场景、技能、流水线全都照常可用。真要用 OAuth 时，也可以在启动后进管理台 `http://<主机>/admin` 填 client_id / client_secret，不必回头改这份文件。

**3. 机器人凭据（接入 GitCode / 飞书 时才需要）** —— `configs/global-bot-token.json`

```bash
cp configs/global-bot-token.example.json configs/global-bot-token.json
# 再填入 GitCode / 飞书机器人凭据
```

## 运行时开关（环境变量）

- `GRAPE_DISPATCH_SCENE_STRICT`（默认 `0`，即关闭）：设为 `1` 后，当 issue 解析出的场景未在所属仓库应用时，派发直接失败并给出可读原因，不再广播。仅覆盖 legacy 派发路径，plugin/事件驱动派发不受影响。建议在存量脏场景绑定清理完成后再打开。
- `GRAPE_SCENE_SCOPE_ON_ERROR`（默认空，即 `deny`）：技能 scope 查询异常（`source=db_error`）的兜底策略。设为 `allow` 时，未显式传 `on_error` 的入口（保存预检/audit 等）在 DB 故障期也按放行处理并记日志 + 计数。**仅作 DB 故障期兜底**：派发入口（`scene_targets._node_scope_check`）已对 db_lock 锁超时类瞬时异常自动降级放行（`on_transient="allow"`，Issue #6795），真实 scope 冲突与非瞬时故障仍 deny；此开关影响进程内全部入口，故障恢复后应关闭。计数器 `grape_scene_skill_scope_db_error_total{policy}` 可在 `/metrics` 观察（告警规则 `GrapeSceneSkillScopeDbErrorHigh`，见 `deploy/alerts.yml`）。
- `GRAPE_AUTHZ_MODE`（默认 `shadow`）：守卫级 PEP（`authz_pep.authorize()` 及其上的守卫）的基础模式，四个进程都生效。值域 `off | shadow | enforce`。`shadow` 照常判定但只写日志，不改变任何 allow/deny 结果；`off` 关闭该层，只应作为显式退出开关——启动打印 WARNING，值拼错会回落 `off` 并在启动行显示 `raw=…`。
- `GRAPE_AUTHZ_GLOBAL`（默认 `shadow`）：路由级 PEP 中间件的基础模式，仅在 mgmt 进程安装。值域与语义同 `GRAPE_AUTHZ_MODE`。切 `enforce` 前须让 `[AUTHZ_GLOBAL]` 启动行的 `unmapped=0`（见 `docs/AUTHZ-CAPABILITY-COVERAGE.md` 硬规则 4），且每条 shadow allowlist 都有 `review_on`。`GRAPE_AUTHZ_ENFORCE_MODULES` 与 `GRAPE_AUTHZ_FAIL_CLOSED_WRITES` 只在基础模式为 `shadow` 时生效。
