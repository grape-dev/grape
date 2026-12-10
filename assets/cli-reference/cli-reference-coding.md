# grape CLI 命令全集（coding）

> 本文件由 `scripts/build-cli-reference-cards.py` 从 coding 域官方技能的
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
# 轮询任务直至终态   只读
grape tasks wait --task-id t_xxx --timeout 120 --interval 3 --json-out
# 通知（等待人工确认等场景）
grape tasks notify
# tasks 组仅有 complete/current/notify/wait（实测 0.3.3——wait 存在，轮询终态用 `tasks wait --task_id <id>`）
grape tasks close / mine / start / status / clarify
```

### `grape issues`

```bash
# 读取 Issue 全貌
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out
# Issue pipeline（防重复 A2A 检查）
grape issues pipeline --owner {owner} --repo {repo} --number {n} --json-out
grape issues list --owner {owner} --repo {repo} --json-out
# 向上游提问（--issue_id 优先用注入的 `$GRAPE_ISSUE_ID`）
grape issues clarify --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"message":"..."}'
# User-only 命令——session token (tk_) 会 403——本技能不使用
grape issues confirm done / status
```

### `grape git-repo`

```bash
# 读取 Issue 评论
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
# 回贴 Issue 评论
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} --json '{"body":"[Role Agent] 结论"}'
# Issue 详情
grape git-repo issues get --owner {owner} --repo {repo} --number {n} --json-out
# Issue 列表
grape git-repo issues list --owner {owner} --repo {repo} --state all --per_page 20 --json-out
# PR 列表
grape git-repo pulls list --owner {owner} --repo {repo} --state open --per_page 100 --page 1 --json-out
# 创建 PR（head/base 在 --json 请求体，非独立旗标；body 含 title/head/base/body/auto_close_issues；另默认带 `"prune_source_branch": true`——bool，PR 合并后自动删除源分支，与关联字段并列；旧契约报 `unknown request field(s)` → 删该字段重试并在 `actions`/`conclusion` 注明降级）
grape git-repo pulls create --owner {owner} --repo {repo} --json '{"title":"feat: #{n} 标题","head":"feat/issue-{n}","base":"'"$WORK_BRANCH"'","body":"## 概述\n\n实现 Issue #{n}：{需求摘要}。\n\n## 改动\n- {要点}\n\n## 测试\n- {测试命令}通过","related_issue_nums":["#{n}"],"auto_close_issues":true}'
# 更新 PR（body/labels/title）
grape git-repo pulls update --owner {owner} --repo {repo} --number {pr} --json '{"body":"## 概述\n\n自动实现 Issue #{n}：{需求摘要}","labels":"auto-pr"}'
# PR 行内评论（审查意见）
grape git-repo pulls comments list --owner {owner} --repo {repo} --number {pr} --json-out
# 发 PR 评论（修改告知/追问）
grape git-repo pulls comments create --owner {owner} --repo {repo} --number {pr} --json '{"body":"[Coding Agent] 已根据审查意见完成修改，请重新审查。"}'
# PR 变更文件
grape git-repo pulls files --owner {owner} --repo {repo} --number {pr} --json-out
# 分支列表
grape git-repo branches --owner {owner} --repo {repo} --per_page 50 --json-out
# 提交历史
grape git-repo commits --owner {owner} --repo {repo} --per_page 10 --json-out
# 仓库信息
grape git-repo repo --owner {owner} --repo {repo} --json-out
grape git-repo tree --owner {owner} --repo {repo} --ref main --json-out
# 文件内容
grape git-repo contents --owner {owner} --repo {repo} --path README.md --raw
# 创建 Issue
grape git-repo issues create --owner <o> --repo <r>
# 更新 Issue
grape git-repo issues update --owner <o> --repo <r> --number <n>
# PR 详情
grape git-repo pulls get --owner <o> --repo <r> --number <n>
# 合并 PR
grape git-repo pulls merge --owner <o> --repo <r> --number <n>
# 无删除接口——仅 branches list 可查，删除需人工
grape git-repo branches delete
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

### `grape commands`

```bash
# 列出可调用命令（命令发现）
grape commands [pattern]
# 列出所有命令
grape commands
```

### `grape <group>`

```bash
grape <group> --help
grape <group> <verb> --help
```

### `grape git`

```bash
grape git status
grape git clone https://gitcode.com/owner/repo.git
grape git pull
grape git add -A
grape git config user.name "$BOT_USERNAME"
grape git config user.email "$BOT_USERNAME@noreply.git.com"
grape git commit -m "feat: #7 描述"
grape git push origin feat/issue-7
grape git checkout -b feat/issue-7 "origin/$WORK_BRANCH"
grape git checkout feat/issue-5
grape git add .
grape git commit -m "feat: deploy skill refactor"
grape git push origin feat/issue-5
# 透传类命令不存在（可能落入 shell/怪异输出）——用 `grape git-repo ...` 具体命令
grape git <verb>
# 本地 git 透传 + 进程内凭据注入（仅 gitcode.com）   取决于子命令
grape git <args>
grape git add -A && grape git commit -m "feat(#$ISSUE_NUMBER): {切片} 实现"
grape git push origin "feat/issue-$ISSUE_NUMBER"
```

### `grape skills`

```bash
# 技能列表
grape skills list
```

### `grape knowledge`

```bash
# 知识清单
grape knowledge list
# 合并注入上下文（项目知识基线等）
grape knowledge context --repo {owner}/{repo} --agent_type coding --json-out
# 读取知识文件全文
grape knowledge content --repo {owner}/{repo} --file {path} --json-out
# 知识基线命令不存在——基线由服务端 prompt 内联注入
grape knowledge context / content
# 不存在，知识基线由 prompt 内联注入
grape knowledge context/content
```

### `grape events`

```bash
# 事件详情
grape events detail --seq <n>
```

### `grape api`

```bash
# 已移除——平台 API 直连通道取消，一律走具体命令
grape api
```

### `grape scenes`

```bash
grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out
```
