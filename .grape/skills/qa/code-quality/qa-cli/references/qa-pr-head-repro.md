# 变更验证 · 按 PR head 复跑仓库自带测试（Step 4a）

> Step 4 五维中「变更验证」的取证补充：Step 4b 只核对 claim 命令，本节真的**按 PR head 落地并跑受检仓库自带测试**。只读取证——复用 Step 4 已解析的 `$HEAD_SHA`（`pulls get` 的 `head.sha`），**禁止**用 `$WORK_BRANCH` 的 HEAD 冒充 PR head、**禁止** `git checkout`/`git switch`（不切工作树、不建本地分支、不改他人工作区）。
> 临时目录：见仓库根 `references/temp-dir-snippet.md`（取 TMP/RUN，唯一命名）；落地目录由 `$RUN` 派生，禁止在共享临时根下写按 PR 号拼出的固定目录字面量（会被 `scripts/check_temp_dir_usage.py` 判 `fixed-root` 新增 finding）。

**合规声明**：本节仅做「变更验证」的合法取证——经平台 `contents --ref {head_sha} --raw` 读取 PR head 的公开文件内容，落地到**任务私有**临时目录后本地复算；不占用探索 workspace、不切换 git 工作区、不触碰他人数据；落地文件只用于本工位复算，随 `$REPRO_DIR` 回收，不作跨阶段数据通道。

```bash
# 前置：Step 4 已解析 $HEAD_SHA / $REPO_OWNER / $REPO_NAME / $PR_NUMBER（缺 $HEAD_SHA 时现取；取不到不外推）
HEAD_SHA="${HEAD_SHA:-$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha",""))')}"
if [ -z "$HEAD_SHA" ]; then
  echo "变更验证 unobserved（原因：head-unavailable）"
else
  # 任务级临时目录：$RUN 由 references/temp-dir-snippet.md 片段创建，本次落地目录再派生一层
  REPRO_DIR="$(mktemp -d "$RUN/repro.XXXXXX")"
  if [ -z "$REPRO_DIR" ]; then
    echo "变更验证 unobserved（原因：temp-unwritable）"
  else
    # 逐文件按 PR head 落地：contents 一律 --ref "$HEAD_SHA" --raw（禁止 WORK_BRANCH HEAD 冒充、禁止 git checkout）
    FAILS=""
    FILES="$(grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); fs=d if isinstance(d,list) else d.get("files",[]); [print(x.get("filename","")) for x in fs]')"
    for f in $FILES; do
      d="$(dirname "$f")"
      mkdir -p "$REPRO_DIR/$d" 2>/dev/null || { FAILS="$FAILS materialize:$f"; continue; }
      grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$f" --ref "$HEAD_SHA" --raw \
        > "$REPRO_DIR/$f" 2>/dev/null || FAILS="$FAILS materialize:$f"
    done
    if [ -n "$FAILS" ]; then
      echo "变更验证 unobserved（原因：materialize:${FAILS# }）"
    elif ! command -v bash >/dev/null 2>&1; then
      echo "变更验证 unobserved（原因：dep-missing:bash）"
    else
      # 受检仓库自带测试入口：scripts/run-checks.sh 优先，缺失回退 scripts/check-all.sh（择一）
      RUNNER=""
      [ -f "$REPRO_DIR/scripts/run-checks.sh" ] && RUNNER="scripts/run-checks.sh"
      [ -z "$RUNNER" ] && [ -f "$REPRO_DIR/scripts/check-all.sh" ] && RUNNER="scripts/check-all.sh"
      if [ -z "$RUNNER" ]; then
        echo "变更验证 unobserved（原因：no-test-command）"
      else
        ( cd "$REPRO_DIR" && bash "$RUNNER" ) > "$RUN/repro-test.log" 2>&1
        echo "变更验证 observed（证据=local-recompute:$RUNNER,rc=$?）"
      fi
    fi
    # 作用域内清理：只回收本次 $REPRO_DIR（不越出 $RUN/$TMP，不清理共享根）
    rm -rf "$REPRO_DIR"
  fi
fi
```

**五档 unobserved 降级（显式记录，不静默跳过）**

| 档位 | 触发判据 | 记录（唯一写法） |
|------|----------|------------------|
| `head-unavailable` | `pulls get` 取不到非空 `head.sha` | `变更验证 unobserved（原因：head-unavailable）` |
| `temp-unwritable` | `$RUN` 下建不出 `$REPRO_DIR` | `变更验证 unobserved（原因：temp-unwritable）` |
| `materialize:{file}` | 任一文件 `contents --ref "$HEAD_SHA" --raw` 落地失败 | `变更验证 unobserved（原因：materialize:{file}）` |
| `dep-missing:{tool}` | 本工位缺 `bash`（或所选入口的运行依赖） | `变更验证 unobserved（原因：dep-missing:{tool}）` |
| `no-test-command` | 受检仓库根既无 `scripts/run-checks.sh` 也无 `scripts/check-all.sh` | `变更验证 unobserved（原因：no-test-command）` |

- 五档只表示「本工位未观察到复跑结果」，**不等于**测试失败或 CI 失败：**禁止**据此判 fail、记 Critical/Required、或据此发起 Step 5 A2A 打回；打回判据仍按 Step 1 实测发现与 Step 5 的 Critical/Required 口径。
- 红线：不得拿 `$WORK_BRANCH` HEAD 的复算结果冒充 PR head 复算；不得 `git checkout`；落地/清理一律限定在 `$REPRO_DIR`（唯一性来自 `mktemp`，不是 PR 号或 Issue 号）。