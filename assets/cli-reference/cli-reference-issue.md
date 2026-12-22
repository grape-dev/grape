# grape CLI 命令全集（issue）

> 本文件由 `scripts/build-cli-reference-cards.py` 从 issue 域官方技能的
> `references/grape-cli-reference.md` 合并去重生成；**勿手工编辑**，CLI 迭代后重跑脚本刷新。
> 本文件只列命令面；认证与安装见下，动手前按需查阅。

## 认证与安装（务必先读）

- 认证：`grape` 自动读取服务端注入的 `$GRAPE_SESSION_TOKEN`（任务级临时 token），无需手动 export。
  **严禁**从数据库、配置文件、日志或历史中寻找/猜测其他 token；不得把 token 写进文件、日志或评论。
- 已安装：`grape --version`（要求 ≥ 0.3.2）。未安装或版本过低：从官方源安装/升级
  `timeout 300 pip install --upgrade git+https://gitcode.com/grape-dev/grape-cli.git`，装好后重跑 `grape --version`。
- **禁止** `pip install grape`（PyPI 同名包不是本 CLI）；**禁止** curl/requests 直连平台 API 绕过 CLI。
- 契约过期/命令不识别：先 `grape refresh` 再重试。
- 不确定命令：`grape commands <pattern>` 或 `grape <group> <verb> --help`，不要凭印象拼写。
- 401 = 凭据失效（说明即可，不换 token 绕行）；403 = 无权限（停止并请管理员/维护者配置）。

## 命令（按命令组）


### `grape tasks`

```bash
# 查看分配给自己的当前任务（执行前必读）
grape tasks current --json-out
# 任务收尾（结构化字段必填）
grape tasks complete --json '{"result_text":"结论","actions":[],"conclusion":"","artifacts":[],"issue_summary":"","next_step":""}'
# 通知（等待人工确认等场景）
grape tasks notify --json '{"assignee":"{user}","repo_key":"owner/repo","issue_number":N,"task_description":"..."}'
# tasks 组仅有 complete/current/notify/wait（实测 0.3.3——wait 存在，轮询终态用 `tasks wait --task_id <id>`）
grape tasks close / mine / start / status / clarify
# 关闭 Issue 的任务（关闭 Issue 后必做）
grape tasks close --json '{"repo_key":"{owner}/{repo}","issue_number":{n}}'
grape tasks wait --task-id t_xxx --timeout 120 --interval 3 --json-out
```

### `grape issues`

```bash
# 读取 Issue 全貌
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out
# `--owner` `--repo` `--number` `--json-out`   Issue 路线图（查重复 A2A）
grape issues pipeline --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
# User-only 命令——session token (tk_) 会 403——本技能不使用
grape issues confirm done / status
# Issue 事件历史（读 Session 历史，防重复分析）
grape issues events --owner {owner} --repo {repo} --number {n} --json-out
# questions 收字符串或字符串数组（数组按换行拼接、去空项）
grape issues awaiting-input --issue_id ${GRAPE_ISSUE_ID:-{issue_id}} --json '{"questions":["问题1","问题2"],"reason":"..."}' --json-out
grape issues create --owner {owner} --repo {repo} --json '{"title":"...","description":"...","assignee":"{user}"}'
# `--owner` `--repo` `--status` `--sort_order` `--mode` `--assignees` `--json-out`   Issue 列表（阶段/状态聚合）
grape issues list
# `--issue_id` `--json '{\"status\":\"...\"}'` `--json-out`   更新 Issue 状态（user_only）
grape issues status
```

### `grape git-repo`

```bash
# 读取 Issue 评论
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
# 回贴 Issue 评论
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} --json '{"body":"[Role Agent] 结论"}'
# Issue 列表
grape git-repo issues list --owner "$REPO_OWNER" --repo "$REPO_NAME" --state all --per_page 20 --json-out
# PR 列表
grape git-repo pulls list --owner "$REPO_OWNER" --repo "$REPO_NAME" --state all --per_page 10 --json-out
# 仓库标签列表
grape git-repo labels list --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out
# 文件内容
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path CODEOWNERS --ref main --json-out
# 仓库信息
grape git-repo repo --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out
# 创建标签（不存在时先创建）
grape git-repo labels create --owner "$REPO_OWNER" --repo "$REPO_NAME" --json '{"name":"type:feature","color":"#0e8a16"}'
# 更新 Issue
grape git-repo issues update --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json '{"labels":"spec-ready,blog-issue"}'
# 无删除接口——仅 branches list 可查，删除需人工
grape git-repo branches delete
# Issue 详情
grape git-repo issues get --owner <o> --repo <r> --number <n>
# 创建 Issue
grape git-repo issues create --owner <o> --repo <r>
# 创建 PR
grape git-repo pulls create --owner <o> --repo <r>
# PR 详情
grape git-repo pulls get --owner <o> --repo <r> --number <n>
# 合并 PR
grape git-repo pulls merge --owner <o> --repo <r> --number <n>
# PR 变更文件
grape git-repo pulls files --owner <o> --repo <r> --number <n>
# 分支列表
grape git-repo branches --owner <o> --repo <r>
# 提交历史
grape git-repo commits --owner <o> --repo <r>
grape git-repo tree --owner {owner} --repo {repo} --depth single --json-out
grape git-repo milestones --owner {owner} --repo {repo} --state all --json-out
```

### `grape a2a`

```bash
# 交办下一环节（如需）
grape a2a handoff --json '{"agent":"<next>","payload":{...}}'
```

### `grape --version`

```bash
grape --version
```

### `grape refresh`

```bash
# 刷新契约缓存
grape refresh
```

### `grape events`

```bash
# 事件详情
grape events detail --seq {seq} --json-out
```

### `grape api`

```bash
# 已移除——平台 API 直连通道取消，一律走具体命令
grape api
```

### `grape git`

```bash
# 透传类命令不存在（可能落入 shell/怪异输出）——用 `grape git-repo ...` 具体命令
grape git <verb>
grape git clone https://gitcode.com/owner/repo.git
grape git checkout feat/issue-5
grape git add .
grape git commit -m "feat: deploy skill refactor"
grape git push origin feat/issue-5
grape git log --oneline -20 --all
grape git status
```

### `grape knowledge`

```bash
# 知识基线命令不存在——基线由服务端 prompt 内联注入
grape knowledge context / content
# 知识清单
grape knowledge list
grape knowledge stats --repo {owner}/{repo} --json-out
grape knowledge detail --knowledge_id {id} --json-out
# 合并注入上下文（项目知识基线等）
grape knowledge context --repo {owner}/{repo} --agent_type issue --json-out
# 读取知识文件全文
grape knowledge content --repo {owner}/{repo} --file {path} --json-out
# 不存在——知识基线由平台 prompt 内联注入（服务端维护，Agent 不自取）
grape knowledge context/content
```

### `grape commands`

```bash
# 列出所有命令
grape commands
# 列出可调用命令（命令发现）
grape commands [pattern]
```

### `grape skills`

```bash
# 技能列表
grape skills list
```

### `grape repos`

```bash
grape repos project info --owner {owner} --repo {repo} --json-out
```

### `grape <group>`

```bash
grape <group> <verb> --help
grape <group> --help
```
