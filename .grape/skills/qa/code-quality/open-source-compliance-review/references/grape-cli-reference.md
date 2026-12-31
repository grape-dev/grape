# grape CLI 命令参考（open-source-compliance-review 专用子集）

> 事实基线：grape CLI 契约（≥0.3.4；0.3.4 起支持 `$GRAPE_AUTH_FILE` 文件通道）。
> **执行边界**：本技能只读；删除/合并/标记类命令一律不执行。使用方确需执行时，先 dry-run 演练并人工确认。以下为**基线子集**：本 skill 实际用到的命令 + 少量用于交叉验证的命令（已标注「仅交叉验证」）。

## 1. 安装与就绪检查

- 通常预装；未装/版本过低自行安装：`python -m pip install git+https://gitcode.com/grape-dev/grape-cli.git`（平台公开安装源），验证 `grape --version`。
- 不 curl 直连 API 安装/调用。

## 2. 认证与配置

- 凭据由服务端注入，`grape` 自动读取，不需手动 export：直连模式为 `$GRAPE_SESSION_TOKEN`；
  worker/aishell 模式 token 会被 dsh scrub，改由 `$GRAPE_AUTH_FILE`（0600 文件）到达。
  `$GRAPE_AUTH_READY=1` 表示本次任务已注入凭据（不代表可用），前置检查三者任一成立即可。
- 会话级 `tk_` 对账户/平台管理类端点（auth/skills 等）返回 403 属正常（本 skill 一般用不到）。

## 3. 常用命令（qa 审查子集）

```bash
# 任务上下文
grape tasks current --json-out
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out
grape events detail --seq {seq} --json-out
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
grape scenes detail --scene_id {scene_id} --json-out          # 场景节点核验（回读 resolvable / scope_check）

# PR 审查材料（全只读）
grape git-repo pulls list --owner {owner} --repo {repo} --state open --json-out
grape git-repo pulls get --owner {owner} --repo {repo} --number {pr} --json-out
grape git-repo pulls files --owner {owner} --repo {repo} --number {pr} --json-out      # 变更清单 + patch diff
grape git-repo pulls comments list --owner {owner} --repo {repo} --number {pr} --json-out
grape git-repo commits --owner {owner} --repo {repo} --sha {head_sha} --per_page 100 --json-out   # 本 PR commit（取到 base.sha 为止）
grape git-repo contents --owner {owner} --repo {repo} --path {path} --ref {sha} --raw  # 新增文件全文

# 报告发布（唯一写操作：PR 评论；--json-out 回读 comment id 取 note_id/id）
grape git-repo pulls comments create --owner {owner} --repo {repo} --number {pr} --json-out \
  --json '{"body":"[QA Agent] ..."}'

# 收尾 / 交接
grape tasks complete --json '{"result_text":"...","next_step":"done","verdict":"{pass|fail}","actions":[],"conclusion":"","issue_summary":""}'
# 本技能不发起跨场景交棒（单节点场景，handoff=complete）
grape tasks wait --task-id {id}                       # 异步任务轮询
grape feedback submit --json '{"category":"suggestion","feedback_kind":"skill_quality","title":"[Agent feedback] ...","description":"source_agent=qa; skill=open-source-compliance-review; location={file:line}; repro={steps}; expected={...}; actual={...}"}' --json-out   # Agent feedback 审视用（runbook Step 5b；只接受 --json，无独立 flag）
```

## 4. 命令限制与不存在的能力

- **命令遮蔽**：`tasks status get` 不可执行，查询任务状态用 `tasks wait --task-id`。
- **不存在 `grape api` 逃生舱**（v0.2.2 已移除）；契约未覆盖端点无法 CLI 调用，不 curl 直连。
- **不存在 / 已移除（≠ 禁止使用）**：`pulls commits`（不存在；取本 PR commit 用 `grape git-repo commits --sha {head_sha} --per_page 100 --json-out`，取到 base.sha 为止）、`tasks status get`（命令遮蔽，用 `tasks wait --task-id`）、`tasks create`（已移除）、`grape api` 逃生舱（已移除）、流式输出与交互式提示。
- **存在但**本技能**禁止使用**：`repos create`/`repos remove`（仓库创建/删除）、`issues update`/`pulls merge`、`repos bot token set`（Token 管理）、`git-repo issues update`（改 Issue 正文）等写操作。
- 本 skill **不使用**：`pulls merge`（禁合并）、`git-repo issues update`（不改 Issue body）、任何 `grape git` 写子命令。

## 5. 退出码

`0` 成功 · `1` 通用错误 · `2` 用法错误 · `≥400` HTTP 透传 · `130` Ctrl+C

## 6. 安全与边界

- token 不写文件/日志/评论；403 → 停止并说明需维护者权限；401 → 凭据失效说明，不换 token。
- 禁止读取 Grape 内部 data/、configs/、sessions.db。
- 报告中敏感值掩码（`ghp_****`），只留文件+行号/commit sha 定位。
