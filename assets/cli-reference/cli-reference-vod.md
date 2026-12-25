# grape CLI 命令全集（vod）

> 本文件由 `scripts/build-cli-reference-cards.py` 从 vod 域官方技能的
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
# tasks 组仅有 complete/current/notify/wait（实测 0.3.3——wait 存在，轮询终态用 `tasks wait --task_id <id>`）
grape tasks close / mine / start / status / clarify
# 通知（等待人工确认等场景）
grape tasks notify
```

### `grape issues`

```bash
# 读取 Issue 全貌
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out
# Issue pipeline（防重复 A2A 检查）
grape issues pipeline --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
# 向上游提问（--issue_id 优先用注入的 `$GRAPE_ISSUE_ID`）
grape issues clarify --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"message":"..."}'
# Issue 列表（历史全貌/判断重复）
grape issues list --owner {owner} --repo {repo} --json-out
# 澄清时显式声明待用户补充（置 awaiting_input + 触达；vod/issue 会话可用，changed:true=成功）。`--issue_id` 用注入的 `$GRAPE_ISSUE_ID`（未注入降级 `issues detail` 的 `id`），非 ISSUE_NUMBER
# questions 收字符串或字符串数组（数组按换行拼接、去空项）
grape issues awaiting-input --issue_id {issue_id} --json '{"questions":["问题1","问题2"],"reason":"..."}' --json-out
# PUT   ✅ 可执行（`--issue_id/--json`，变更命令）
grape issues status
# GET   ✅ 可执行（`--json-out`）
grape issues mine
# 创建 Issue（反馈转 Issue）
grape issues create --owner {owner} --repo {repo} --json '{"title":"...","description":"..."}'
grape issues events --owner {owner} --repo {repo} --number {n} --json-out
```

### `grape git-repo`

```bash
# 读取 Issue 评论
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
# 回贴 Issue 评论
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} --json '{"body":"[Role Agent] 结论"}'
grape git-repo labels list --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out
# 仓库信息
grape git-repo repo --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out
grape git-repo labels create --owner "$REPO_OWNER" --repo "$REPO_NAME" --json '{"name":"blog-vod","color":"#f9d0c4"}'
# 更新 Issue
grape git-repo issues update --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json '{"labels":"blog-vod,type:feature"}'
# 无删除接口——仅 branches list 可查，删除需人工
grape git-repo branches delete
# Issue 列表
grape git-repo issues list --owner XOcto --repo grape-cli
# Issue 详情
grape git-repo issues get --owner <o> --repo <r> --number <n>
# 创建 Issue
grape git-repo issues create --owner <o> --repo <r>
# PR 列表
grape git-repo pulls list --owner <o> --repo <r>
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
# 文件内容
grape git-repo contents --owner <o> --repo <r> --path <p>
# 仓库目录树（看是否已有 skills/ 子目录）
grape git-repo tree --owner {owner} --repo {repo} --depth single --json-out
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
grape git status
grape git pull
grape git log --oneline -20
```

### `grape knowledge`

```bash
# 知识基线命令不存在——基线由服务端 prompt 内联注入
grape knowledge context / content
# 知识清单
grape knowledge list
# 各类知识数量，判断是否有沉淀
grape knowledge stats --repo {owner}/{repo} --json-out
# 读取单条知识全文
grape knowledge detail --knowledge_id {id} --json-out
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
# 项目知识基线：project-graph.md + project-capabilities.md 全文 + meta（degraded/commit/branches）
grape repos project info --owner {owner} --repo {repo} --json-out
```

### `grape <group>`

```bash
grape <group> --help
grape <group> <verb> --help
```
