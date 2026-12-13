# 工作区无目标仓库 worktree：只读取证

> 适用形态：qa 任务工作区**没有目标仓库工作树**（只剩 `.skills/`、`.project-info/` 等注入目录），或会话 git 只读（`GRAPE_GIT_WRITABLE=false`）。
> 调用位置：`references/qa-runbook.md` Step A0 之后、Step A1 之前（判定门 → 路径 A/B 降级）。本文只补「**未物化**」形态，不重定义 #4381（工具链探活）、#4382（工作树=基线）、#4074（不改工作区验证）、#4092（提交序列核对）。
> 临时目录：见仓库根 `references/temp-dir-snippet.md`（取 TMP/RUN，唯一命名）；本文所有临时产物一律写 `$RUN/...`，不写固定名、不写仓库工作区。

## 0. 结论口径（先读）

| 状态 | 判据 | 报告写法 |
|------|------|---------|
| `observed(pr_head)` | 路径 A 成功（`rev-parse HEAD` == `head.sha`），静态证据与文件内容取自该树 | 代码检视结论（本任务实测） |
| `unobserved(环境不满足: worktree-absent\|materialize-failed\|ci-unavailable)` | 无本 runtime 证据，必须写清原因 | ⚠️ 未确认（未获得证据：<原因>） |
| `peer_runtime(未复核)` | peer runtime 记录、CI 绿标、PR 自述 | 单列，注明「证据来源：peer runtime / CI，非本任务实测」，**不计入 `observed`** |

- **不得**因「工作区没有代码」直接判通过或跳过：判定门命中 `absent` 必须走路径 A 或路径 B，并落下上表三态之一。
- **缺证据时「合并检查」只能写 `⚠️ 未确认`，禁止写 ✅。**
- **仓库门禁（`make test`、`npm test`、`mvn test` 等）不由本技能复跑**：审查是静态判定，全量门禁在任务命令窗口内跑不完，超时被杀会把「没跑完」写成「失败」。门禁结论只取 CI 检查（`grape git-repo checks list --owner … --repo … --ref <head sha>`），取不到即 `unobserved(ci-unavailable)`，不得自起测试/构建。

## 1. 判定门（唯一允许的工作区检查）

```bash
HEAD_SHA=$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | jq -r '.head.sha')
WS="${TASK_WORKSPACE_DIR:-$PWD}"
# 关联仓库场景：$GRAPE_LINKED_WORKTREES 非空时其路径优先探针（取对应 repo_key 的 dir）
git -C "$WS" rev-parse --is-inside-work-tree 2>/dev/null   # 仅 true = 有
git -C "$WS" rev-parse --show-toplevel 2>/dev/null         # 顶层须是本仓库工作区，不是外层父仓库
echo "worktree=$(git -C "$WS" rev-parse --is-inside-work-tree 2>/dev/null || echo absent)"
```

- 两个探针都通过（`true` 且 `--show-toplevel` 指向目标仓库根）→ `worktree=present`，按既有取证路径继续（本文件不适用）。
- stdout 非 `true`（空 / `false`）、退出码非 0（`fatal: not a git repository`）或 `--show-toplevel` 落在**外层父仓库**（工作区只是某个大仓的子目录，目标仓库并未挂载）→ `worktree=absent`，进入第 2 步。
- `HEAD_SHA` 为空（`pulls get` 失败或无 `head.sha`）→ 直接按路径 B 静态取证，标 `unobserved(环境不满足: materialize-failed)`。
- `jq` 不可用时，`head.sha` 与 `contents` 的 base64 均可用 python3 一行替代解析（`python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["head"]["sha"])'`）。
- **探针例外**：本流程仅允许 `git -C … rev-parse`（`--is-inside-work-tree` / `--show-toplevel`）与 `test -d` 两类只读探针；**不得**用 `cat` / `ls` / `grep` 翻 workspace 采集证据（见 runbook「明确禁止」）。

## 2. 路径 A：临时目录物化 PR head + 只读检视

只读、一次性目录，不写工作区、不 push、不改 PR：

```bash
# --- 临时目录统一片段（references/temp-dir-snippet.md）---
TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"
[ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
if ! ( : > "$TMP/.grape-write-probe.$$" ) 2>/dev/null; then
  TMP="$(mktemp -d)" || exit 1
fi
rm -f "$TMP/.grape-write-probe.$$" 2>/dev/null
RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
# --- 片段结束：后续临时文件一律写 "$RUN/..." ---
command -v git >/dev/null 2>&1 || { echo "unobserved(toolchain-mismatch)"; exit 0; }
TREE="$RUN/pr-$HEAD_SHA"
git init -q "$TREE" && git -C "$TREE" remote add origin "https://gitcode.com/${REPO_FULL_NAME}.git"
# 逐级降级：PR head ref → 直取 head sha
git -C "$TREE" fetch -q --depth 1 origin "+refs/merge-requests/${PR_NUMBER}/head:refs/qa/pr" \
  || git -C "$TREE" fetch -q --depth 1 origin "+refs/pull/${PR_NUMBER}/head:refs/qa/pr" \
  || git -C "$TREE" fetch -q --depth 1 origin "$HEAD_SHA"
git -C "$TREE" reset -q --hard "$HEAD_SHA"
git -C "$TREE" rev-parse HEAD          # 必须 == $HEAD_SHA，否则按物化失败处理
```

- `refs/merge-requests/N/head` 为 **GitCode 实测口径**（2026-12：`ls-remote` 只暴露 `refs/merge-requests/N/head`，`refs/pull/N/head` 不存在）；链上保留 `refs/pull/` 与直取 sha 两级只为兼容其它托管后端，不改变「物化失败 → 路径 B」的判定。
- 物化失败（私有仓匿名 fetch 被拒、ref 与 sha 都取不到、`rev-parse HEAD` ≠ `HEAD_SHA`）→ 转第 3 步路径 B，标 `unobserved(环境不满足: materialize-failed)`；**不取额外 token**，只用公开 URL。
- 物化成功但 `rev-parse HEAD` ≠ `HEAD_SHA` → 同上按物化失败处理，**不得**在错误树上取证。

### 2.1 物化树上的检视范围

- 可做：diff 逐行核对、上下文代码阅读、调用链静态追踪、配置/测试声明检查、依赖与脚本静态阅读、Markdown 行号引用与锚点/链接可达性核对（核对工具未安装即标「未观察（unobserved）」，不作阻塞项）。
- **禁止**跑构建/测试（`make` / `npm` / `mvn` / `pytest` 一律不跑）：缺文件、缺依赖会产出假失败，全量套件还会吃满命令窗口。
- 需要门禁结论时走 CI：`grape git-repo checks list --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$HEAD_SHA" --json-out`（0.3.4 无 `pulls checks` 子命令）；`total_count=0` 或无记录写 `unobserved(ci-unavailable)`，不得据 PR 自述判绿。

## 3. 路径 B：仅静态物化（禁止跑构建）

无法物化完整树时，按 PR head 逐文件落盘做静态检查：

```bash
FILES="$RUN/pr-files.json"
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out > "$FILES"
# 逐文件取 head 版本（$FILE 取 pulls files 清单路径；base64 解码落盘，二进制同样适用）
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$FILE" --ref "$HEAD_SHA" --json-out \
  | jq -r '.content' | base64 -d > "$RUN/$(printf '%s' "$FILE" | tr '/' '_')"
```

- 可做：变更清单核对、配置/测试声明检查、依赖与脚本静态阅读。
- **禁止**在部分树上跑 `mvn` / `npm` / `make`（缺文件、缺依赖会产出假失败，污染结论）→ 门禁一律 `unobserved(环境不满足: materialize-failed)`。
- 路径 B 的结论只能支撑静态发现，**不能**支撑「测试通过」；也不得把「静态看过没问题」改写成门禁 ✅。

## 4. 三态落到报告

```markdown
### 合并检查
- ✅ 安全通过
- ⚠️ 未确认 — unobserved(环境不满足: worktree-absent)：工作区无目标仓库 worktree，匿名物化被拒，本任务只做静态取证
- ⚠️ CI 门禁 unobserved(ci-unavailable)：未取到 checks 记录
- peer_runtime(未复核) — 证据来源：peer runtime / CI，非本任务实测（不计入 observed）
```

- `observed` 且有代码/文件证据 → 按 `references/findings-format.md` 记录发现。
- `unobserved` 必须写清三类原因之一（`worktree-absent` / `materialize-failed` / `ci-unavailable`），不得用推断补齐。
- 工作流审查五维证据状态同步：本地未检视的「变更验证」维度标 `⚠️ 未观察` + 原因，不评分（`references/workflow-harness-review.md`）。

## 5. 清理与只读边界

```bash
rm -rf "$RUN"
```

- 一次性目录用完即删（`$RUN` 整棵删除，不留残留）；临时文件只写 `$RUN/...`，**不得**写进仓库工作区、不得写进 `.skills/` 注入目录。
- 只读语义：不 `push`、不 `merge`、不改工作区、不改 PR、不留后台进程；合入决策仍由 runbook Step 6b 审核点走人工确认。
- 平台侧「为 qa 任务物化只读 PR head 树」属 `grape-dev/grape` 职责（联动项 grape#1336），本文件不据此阻塞审查。