# grape CLI 命令全集（chat）

> 本文件由 `scripts/build-cli-reference-cards.py` 从 chat 域官方技能的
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
grape tasks wait --task-id t_xxx --timeout 120 --interval 3 --json-out
```

### `grape issues`

```bash
# 读取 Issue 全貌
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out
grape issues pipeline --owner {owner} --repo {repo} --number {number} --json-out
grape issues create --owner {owner} --repo {repo} --json '{"title":"<清晰的需求标题>","description":"<需求描述，含提交人/渠道>"}'
grape issues list --owner {owner} --repo {repo} --json-out
```

### `grape git-repo`

```bash
# 读取 Issue 评论
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
# 回贴 Issue 评论
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} --json '{"body":"[Role Agent] 结论"}'
grape git-repo issues get --owner {owner} --repo {repo} --number {number} --json-out
grape git-repo issues list --owner {owner} --repo {repo} --state open --per_page 100 --json-out
grape git-repo issues update --owner {owner} --repo {repo} --number {number} --json '{"labels":"feature,triaged,PATCH"}'
grape git-repo pulls get --owner {owner} --repo {repo} --number {pr} --json-out
grape git-repo commits --owner {owner} --repo {repo} --per_page 20 --json-out
```

### `grape a2a`

```bash
# 交办下一环节（如需）
grape a2a handoff --json '{"agent":"<next>","payload":{...}}'
```

### `grape --help`

```bash
grape --help
```

### `grape commands`

```bash
grape commands [pattern]
```

### `grape <group>`

```bash
grape <group> --help
grape <group> <verb> --help
```

### `grape refresh`

```bash
grape refresh
```
