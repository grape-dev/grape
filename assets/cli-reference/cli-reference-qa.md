# grape CLI 命令全集（qa）

> 本文件由 `scripts/build-cli-reference-cards.py` 从 qa 域官方技能的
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
# tasks 组仅有 complete/current/notify/wait
grape tasks close / mine / start / status / clarify
# 轮询任务直至终态   只读（轮询）
grape tasks wait --task-id <id> [--timeout=120] [--interval=3] [--json-out]
# 通知（等待人工确认等场景）
grape tasks notify
```

### `grape issues`

```bash
# 读取 Issue 全貌
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out
# Issue pipeline（防重复 A2A 检查）
grape issues pipeline --owner {owner} --repo {repo} --number {n} --json-out
grape issues pending-review --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"review_points":"PR #N 审查通过，请确认是否合入","references":"PR #N"}'
grape issues review-points --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"review_points":"PR #N Critical(src/a.py:42)：...","references":"PR #N"}'
grape issues review-pass --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"target":"done","evidence":"用户确认合入（评论 id）"}'
grape issues review-reject --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"target":"processing","reason":"用户要求修改：{要点}"}'
grape issues events --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | jq -r '.events[] | [.seq,.event_type,.agent_type,.created_at,(.is_agent_conclusion|tostring)] | @tsv' | tail -20
```

### `grape git-repo`

```bash
# 读取 Issue 评论
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
# 回贴 Issue 评论
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} --json '{"body":"[Role Agent] 结论"}'
# PR 评论（结果标记）
grape git-repo pulls comments create --owner "${REPO_FULL_NAME%/*}" --repo "${REPO_FULL_NAME#*/}" --number "$PR_NUMBER" --json '{"body":"[QA Agent] ✅ 测试通过"}'
# 测试通过后自动合并（merge_skill_pr.sh 封装）
grape git-repo pulls merge --owner "$OWNER" --repo "$REPO" --number "$PR_NUMBER" --json-out
# 读 PR 确认被测对象
grape git-repo pulls get --owner "$OWNER" --repo "$REPO" --number "$PR_NUMBER" --json-out
# 查询源分支是否已删（合并后检查）
grape git-repo branches --owner "$OWNER" --repo "$REPO" --per_page 100 --json-out
# 不存在（仅 list）——分支残留人工清理
grape git-repo branches delete
# 创建 PR 是 creator 职责——本技能只测已存在的 PR
grape git-repo pulls create
# PR 变更文件
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
# Issue 列表
grape git-repo issues list --owner XOcto --repo grape-cli
# Issue 详情
grape git-repo issues get --owner <o> --repo <r> --number <n>
# 创建 Issue
grape git-repo issues create --owner <o> --repo <r>
# 更新 Issue
grape git-repo issues update --owner <o> --repo <r> --number <n>
# PR 列表
grape git-repo pulls list --owner <o> --repo <r>
# 仓库信息
grape git-repo repo --owner <o> --repo <r>
# 提交历史
grape git-repo commits --owner <o> --repo <r>
# 文件内容
grape git-repo contents --owner <o> --repo <r> --path <p>
# PR 已有行内评论（上次问题修复核对）
grape git-repo pulls comments list --owner {owner} --repo {repo} --number {pn} --json-out
grape git-repo pulls comments update --owner {owner} --repo {repo} --number {number} --comment_id {note_id} --json @<body_file> --json-out
grape git-repo pulls comments delete --owner {owner} --repo {repo} --number {number} --comment_id {note_id} --json-out
grape git-repo tree --owner {owner} --repo {repo} --ref {branch} --json-out
```

### `grape a2a`

```bash
# 交办下一环节（如需）
grape a2a handoff --json '{"agent":"<next>","payload":{...}}'
```

### `grape api`

```bash
# 已移除（0.2.2 起），且平台禁止直连 API
grape api
```

### `grape knowledge`

```bash
# 不存在，知识基线由 prompt 内联注入
grape knowledge context/content
# 知识清单
grape knowledge list
```

### `grape events`

```bash
# --seq 平台不注入，勿用
grape events detail --seq
grape events list --owner {owner} --repo {repo} --page_size 20 --json-out
```

### `grape --version`

```bash
grape --version
```

### `grape commands`

```bash
# 列出所有命令
grape commands
# 列出全部可调用契约命令，支持 pattern 过滤   只读
grape commands [pattern]
```

### `grape refresh`

```bash
# 强制重新拉取 OpenAPI 契约并缓存   只读
grape refresh
```

### `grape git`

```bash
# 本地 git 透传 + 进程内凭据注入（仅 gitcode.com）   取决于 git 子命令
grape git <args>
grape git clone https://gitcode.com/owner/repo.git
grape git checkout feat/issue-5
grape git add .
grape git commit -m "feat: deploy skill refactor"
grape git push origin feat/issue-5
grape git status
grape git log --oneline -20 --all
grape git show {sha} --stat
```

### `grape scenes`

```bash
grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out
```

### `grape skills`

```bash
# 技能列表
grape skills list
```

### `grape <group>`

```bash
grape <group> --help
grape <group> <verb> --help
```
