# grape CLI 命令参考

## 1. 安装

```bash
pip install grape-cli
# 或从源码安装
pip install git+https://gitcode.com/grape-dev/grape-cli.git
```

验证安装：

```bash
grape --version
grape --help
```

## 2. 认证与配置

### Token 配置

`$GRAPE_SESSION_TOKEN` 由服务端注入到环境，grape **自动读取**——**不要手动传 token、不要 export 其他 token**：

| 方式 | 参数 | 说明 |
|------|------|------|
| 环境变量 | `$GRAPE_SESSION_TOKEN` | 服务端注入，自动读取，无需配置 |

```bash
# 无需任何 token 配置，直接使用
grape tasks current --json-out

# 禁止 `--token «redacted-secret» / export 其他 token（如 BOT_GITCODE_TOKEN、GRAPE_API_TOKEN 等）
```

### Base URL

```bash
grape git-repo issues list --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out
```

## 3. 常用命令

### Issue 管理

| 命令 | 说明 |
|------|------|
| `grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out` | Issue 详情（阶段+事件+流水线） |
| `grape issues pipeline --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out` | 流水线路线（防重复 A2A） |
| `grape git-repo issues list --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out` | Issue 列表 |
| `grape git-repo issues get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out` | Issue 详情（git-repo 通道） |
| `grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out` | Issue 评论列表 |
| `grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER"` | 创建 Issue 评论（结论只走评论，不改写 Issue 正文） |

### 场景核验与 A2A 交办

| 命令 | 说明 |
|------|------|
| `grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --json-out` | 查场景详情；A2A 前确认目标节点 `resolvable=true` 且 `scope_check.ok=true` |

A2A 交办（`agent` 为目标节点名；`--json` body 顶层字段 `agent`/`payload`）：

```bash
grape a2a handoff --json '{
  "agent": "coding",
  "payload": {
    "repository": "'"$REPO_FULL_NAME"'",
    "account": "'"$ACCOUNT"'",
    "issue_number": "'"$ISSUE_NUMBER"'",
    "context": "QA 验收未通过，请按评论违规项修复后重新交办 domain-qa"
  }
}'
```

### 任务管理

| 命令 | 说明 |
|------|------|
| `grape tasks current --json-out` | 当前任务 |
| `grape tasks complete --json '{"result_text":"...","next_step":"done","verdict":"{pass|fail}","actions":[...],"conclusion":"...","artifacts":[...],"issue_summary":"..."}'` | 任务完成自报（会话 token 自动定位，无需 `--task-id`） |

> ⚠️ `tasks` 组只使用 `current` / `complete`；`mine` / `start` / `status` / `close` / `clarify` 不在命令面，不得使用。`next_step` 只取 `done` / `reply_comment` / `a2a_{agent}` / `cross_scene_handoff` 合法枚举，禁自由文本与条件拼接。

### 其他

| 命令 | 说明 |
|------|------|
| `grape refresh` | 刷新契约缓存 |
| `grape commands` | 列出所有命令 |

## 4. 命令限制

| 限制 | 说明 |
|------|------|
| 超时 | 默认 30s，可 `--timeout 120` 调整 |
| 分页 | `?page=1&per_page=20`，最大 per_page=100 |
| Rate Limit | GitCode API: 400 req/min, 4000 req/hour |
| 契约依赖 | 契约命令从 `openapi.json` 动态生成，`grape refresh` 更新 |

## 5. 退出码

| 退出码 | 含义 |
|--------|------|
| 0 | 成功 |
| 1 | 通用/配置错误（缺 token、网络超时等） |
| 2 | 用法错误（click 参数错误） |
| =HTTP(≥400) | API 错误透传（如 401 鉴权失败） |
| 130 | Ctrl+C 用户中断 |

## 6. 安全与边界

1. **凭据只用 grape CLI 三通道**：`GRAPE_AUTH_READY` / `$GRAPE_SESSION_TOKEN` / `$GRAPE_AUTH_FILE`（token 为空≠未认证），不得从数据库/配置文件/日志/历史中寻找其他 token。
2. **禁止访问 Grape 内部数据**：不得读取 data/、configs/、sessions.db、user_accounts 等。
3. **403 处理**：API 返回 403 时停止操作，回复用户「需要管理员/维护者权限」。
4. **token 不落盘**：凭据由 grape CLI 进程内注入并通过 header 传递，不写入任何文件或 git config。
5. **超时必设**：所有 API 调用默认 30s 超时，超时判定失败不 hang。
6. **无 API 逃生舱**：`grape api` 已移除，禁止用 curl / python httpx 等绕过 grape CLI 直连平台 API。