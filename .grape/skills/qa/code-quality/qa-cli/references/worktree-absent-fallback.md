# 工作区无目标仓库 worktree：只读取证与门禁复跑

> 适用形态：qa 任务工作区**没有目标仓库工作树**（只剩 `.skills/`、`.project-info/` 等注入目录），或会话 git 只读（`GRAPE_GIT_WRITABLE=false`），`mvn`/`npm`/`make` 门禁无法在工作区本地复跑。
> 调用位置：`references/qa-runbook-analysis.md` Step A0 之后、Step A1 之前（判定门 → 路径 A/B 降级）。本文只补「**未物化**」形态，不重定义 #4381（工具链探活）、#4382（工作树=基线）、#4074（不改工作区验证）、#4092（提交序列核对）。
> 临时目录：见仓库根 `references/temp-dir-snippet.md`（取 TMP/RUN，唯一命名）；本文所有临时产物一律写 `$RUN/...`，不写固定名、不写仓库工作区。

## 0. 结论口径（先读）

| 状态 | 判据 | 报告写法 |
|------|------|---------|
| `observed(pr_head)` | 路径 A 成功（`rev-parse HEAD` == `head.sha`）且门禁命令有 rc + 关键输出 | ✅ 测试通过（本任务实测，rc=0） |
| `unobserved(环境不满足: worktree-absent\|materialize-failed\|toolchain-mismatch\|deps-unavailable)` | 无本 runtime 实测，必须写清原因 | ⚠️ 测试未确认（未获得证据：{原因}） |
| `not-applicable` | 仓库未声明该门禁（`scripts/run-checks.sh` / `scripts/check-all.sh` / 组成门禁均无；构建类另见 `pom.xml` / `package.json scripts.test` / `Makefile` test 目标） | `unobserved（仓库未声明机器门禁）`（列出已探测路径与命令） |
| `peer_runtime(未复核)` | peer runtime 记录、CI 绿标、PR 自述 | 单列，注明「证据来源：peer runtime，非本任务实测」，**不计入 `observed`** |

- **不得**因「工作区没有代码」直接判通过或跳过：判定门命中 `absent` 必须走路径 A 或路径 B，并落下上表三态之一。
- **缺证据时「合并检查」只能写 `⚠️ 测试未确认`，禁止写 ✅。**
- `peer_runtime(未复核)` 与 `observed` 分列：不默认通过、不替代本任务实测，也不因 CI 绿标就补齐本地未复跑的维度。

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
- `HEAD_SHA` 为空（`pulls get` 失败或无 `head.sha`）→ 直接按路径 B 静态取证，门禁标 `unobserved(环境不满足: materialize-failed)`。
- `jq` 不可用时，`head.sha` 与 `contents` 的 base64 均可用 python3 一行替代解析（`python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["head"]["sha"])'`），不因缺 `jq` 判门禁通过。
- **探针例外**：本流程仅允许 `git -C … rev-parse`（`--is-inside-work-tree` / `--show-toplevel`）与 `test -d` 两类只读探针；**不得**用 `cat` / `ls` / `grep` 翻 workspace 采集证据（见 runbook「明确禁止」）。

## 2. 路径 A：临时目录物化 PR head + 本 runtime 复跑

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
- 物化成功但 `rev-parse HEAD` ≠ `HEAD_SHA` → 同上按物化失败处理，**不得**在错误树上复跑。

### 2.1 门禁命令（按仓探测入口，单次前台 + 超时）

**探测顺序（在物化树根，命中即停；不先假设 `scripts/run-checks.sh` 存在）**

| 序 | 仓库形态 | 复跑命令 | 取证字段 |
|---|---|---|---|
| ① | `scripts/run-checks.sh` | `bash scripts/run-checks.sh` | `SUMMARY run-checks rc=…` |
| ② | `scripts/check-all.sh` | `bash scripts/check-all.sh` | rc + 末 20 行关键输出 |
| ③ | 组成门禁（存在即跑；**最小下限，非全量等价**） | `make lint` 或包管理器 lint；`python3 scripts/check-arch.py`；`python3 scripts/check-openapi-endpoints.py`；相关 `python3 -m pytest` | 逐条 `命令 → rc` |
| ④ | 上述均无 | `not-applicable`（不跑） | `unobserved（仓库未声明机器门禁）` + 已探测路径与命令 |

- 构建/测试类声明不另立等价口径：树根有 `pom.xml` → `mvn -B -q test`、`package.json` 含 `scripts.test` → `npm ci && npm test`、`Makefile` 含 test 目标 → `make test`，存在时并入 ③ 一并取证（仓库声明什么就跑什么，**不替仓库新增测试脚本**）。

```bash
cd "$TREE" || exit 1
if   [ -f scripts/run-checks.sh ]; then GATES="bash scripts/run-checks.sh"
elif [ -f scripts/check-all.sh ];  then GATES="bash scripts/check-all.sh"
else
  GATES="$(
    if [ -f Makefile ] && grep -qE '^lint:' Makefile; then echo 'make lint'
    elif [ -f package.json ] && grep -qE '"lint"[[:space:]]*:' package.json; then echo 'npm run lint'; fi
    [ -f scripts/check-arch.py ] && echo 'python3 scripts/check-arch.py'
    [ -f scripts/check-openapi-endpoints.py ] && echo 'python3 scripts/check-openapi-endpoints.py'
    [ -d tests ] && echo 'python3 -m pytest tests -q'
    true
  )"
fi
[ -n "$GATES" ] || { echo "gate=unobserved（仓库未声明机器门禁；已探测 run-checks.sh / check-all.sh / 组成门禁）"; }
```

- 逐条单次前台复跑（任一 rc≠0 即门禁未通过）：

```bash
printf '%s\n' "$GATES" | while IFS= read -r cmd; do
  [ -n "$cmd" ] || continue
  timeout 900 bash -c "$cmd" > "$RUN/gate.log" 2>&1; rc=$?
  echo "$cmd -> rc=$rc"; tail -20 "$RUN/gate.log"
done
```

- **单次前台执行**：禁止后台常驻、禁止起服务（`npm run dev` / `serve` / `watch` 一律不跑），不重复重试到绿。
- 记录 `rc` 与日志末 20 行作为 `observed` 证据；工具链缺失（`mvn`/`npm` 不存在）标 `unobserved(toolchain-mismatch)`，依赖装不上（`npm ci` 失败 / 私服不可达）标 `unobserved(deps-unavailable)`。
- 复跑只用于取证：不改代码、不提交、不推送；门禁命令只认仓库声明，不替仓库新增测试脚本。

## 3. 路径 B：仅静态物化（禁止跑构建）

无法物化完整树时，按 PR head 逐文件落盘做静态检查：

```bash
FILES="$RUN/pr-files.json"
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out > "$FILES"
# 逐文件取 head 版本（$FILE 取 pulls files 清单路径；base64 解码落盘，二进制同样适用）
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$FILE" --ref "$HEAD_SHA" --json-out \
  | jq -r '.content' | base64 -d > "$RUN/$(printf '%s' "$FILE" | tr '/' '_')"
```

- 可做：变更清单核对、配置/测试声明检查、依赖与脚本静态阅读、Markdown 行号引用与锚点/链接可达性核对（核对工具未安装即标「未观察（unobserved）」，不作阻塞项）。
- **禁止**在部分树上跑 `mvn` / `npm` / `make`（缺文件、缺依赖会产出假失败，污染门禁结论）→ 门禁一律 `unobserved(环境不满足: materialize-failed)`。
- 路径 B 的结论只能支撑静态发现，**不能**支撑「测试通过」；也不得把「静态看过没问题」改写成门禁 ✅。

## 4. 三态落到报告

```markdown
### 合并检查
- ✅ 安全通过
- ⚠️ 测试未确认 — unobserved(环境不满足: worktree-absent)：工作区无目标仓库 worktree，匿名物化被拒，本 runtime 未复跑 mvn test
- 仓库未声明机器门禁（not-applicable / unobserved）— 探测 `scripts/run-checks.sh`、`scripts/check-all.sh`、`lint`/`check-arch`/`check-openapi-endpoints`/`pytest` 均无
- peer_runtime(未复核) — 证据来源：peer runtime，非本任务实测（不计入 observed）
```

- `observed` 且 rc=0 → `✅ 测试通过（本任务实测）`；rc≠0 → `❌ 测试失败` 并按 `references/findings-format.md` 记录失败用例。
- `unobserved` 必须写清四类原因之一（`worktree-absent` / `materialize-failed` / `toolchain-mismatch` / `deps-unavailable`），不得用推断补齐。
- 工作流审查五维证据状态同步：本地未复跑的「变更验证」维度标 `⚠️ 未观察` + 原因，不评分（`references/workflow-harness-review.md`）。

## 5. 清理与只读边界

```bash
rm -rf "$RUN"
```

- 一次性目录用完即删（`$RUN` 整棵删除，不留残留）；临时文件只写 `$RUN/...`，**不得**写进仓库工作区、不得写进 `.skills/` 注入目录。
- 只读语义：不 `push`、不 `merge`、不改工作区、不改 PR、不留后台进程；合入决策仍由 runbook Step 6b 审核点走人工确认。
- 平台侧「为 qa 任务物化只读 PR head 树」属 `grape-dev/grape` 职责（联动项 grape#1336），本文件不据此阻塞审查。
