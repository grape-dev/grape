# 临时目录统一片段（唯一来源）

> 本文件是 grape-skills 仓库**唯一**的临时目录写法来源（Issue #4116 / R1–R3）。
> 所有技能（`skills/**`）与脚本的临时产物必须引用本片段，**禁止各自复制变体**。
> 引用方式：在 SKILL.md / runbook 首次用到临时目录的段落前加一行
> `> 临时目录：见仓库根 `references/temp-dir-snippet.md`（取 TMP/RUN，唯一命名）。`

## 1. 片段（照抄，不要改写）

```bash
TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"; [ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
# 写探测（#13737：解释器缺失 ≠ 注入目录不可用；python3 → python → 空写+unlink，实测不可写才回退；无「删除 + 强制」组合）
if command -v python3 >/dev/null 2>&1; then PYBIN=python3; elif command -v python >/dev/null 2>&1; then PYBIN=python; else PYBIN=""; fi
if [ -n "$PYBIN" ]; then "$PYBIN" -c 'import os,sys; p=os.path.join(sys.argv[1], ".grape-write-probe.%d" % os.getpid()); open(p,"w").close(); os.remove(p)' "$TMP" >/dev/null 2>&1 || { TMP="$(mktemp -d)" || exit 1; }
else PROBE="$TMP/.grape-write-probe.$$"; { ( : > "$PROBE" ) 2>/dev/null && unlink "$PROBE" 2>/dev/null; } || { TMP="$(mktemp -d)" || exit 1; }; fi
RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
```

要点（逐条对应 R1）：

| 行为 | 语义 |
|------|------|
| `TASK_TMPDIR` → `SESSION_DIR` → `mktemp -d` | 平台注入优先；两者同值，任一存在即可用；都没有时自建 |
| `mkdir -p "$TMP"` 失败 → `mktemp -d` | 注入目录在当前命名空间建不出来时回退，**不判断是否沙箱** |
| 写探测未通过（**实测**写入/清理失败）→ `mktemp -d` | 只读挂载等不可写场景统一回退；探针写入即实测，不另设判据 |
| 探测工具缺失不回退：`python3` → `python` → 空写重定向 + `unlink`（#13737） | 解释器不在 PATH 只是工具缺失，**不等于注入目录不可用**，先按序降级探测，降级路径实测失败才回退 |
| 探针同进程「写入 → 实测 → 清理」 | 有解释器时同进程完成；无解释器时空写重定向 + 单文件 `unlink`（无强制位，不构成「删除 + 强制」，Issue #13737）；正常路径探针零残留，回退路径的残留由临时目录整体回收 |
| `RUN=$(mktemp -d "$TMP/run.XXXXXX")` | 每次运行独占子目录；同一任务的并行工具调用各开各的 `$RUN` |

**不判断环境**：宿主机 / bwrap 沙箱 / 云沙箱使用**同一片段**。路径只需在当前文件系统命名空间可创建、可写；不可写就回退 `mktemp -d`，技能侧无需感知沙箱类型。

### 1.1 受限环境替代写法（Issue #13737，按序尝试，命中即停）

> 终端安全门禁对同一命令串内的「删除 + 强制」组合与只读命令的整体 `$(...)` 取值按整段拒绝。§1 片段已内嵌同一条降级链（`python3` → `python` → 空写 + `unlink`）；本节供人工粘贴被拦截时按序手动降级，**禁止回退到「删除 + 强制」**：
> 1. 默认：有解释器时 `python3`/`python` 同进程「写入 → 实测 → 清理」，命令文本内无删除语义；
> 2. 解释器均不可用：写入用空写重定向，清理改单文件 `unlink`（无强制位，不构成「删除 + 强制」组合）——即 §1 片段的 else 分支；
> 3. 仍被拦截：不删除，改用按 PID 命名的空探针并在留痕注明 `probe-residue:1`，由临时目录整体回收；
> 4. 任一路径都须保持「写入探针 → 实测 → 清理 → 不回显敏感值」，输出只允许 `E1` 三值、`E2`、`GIT_MODE`、qa 命中布尔位。

自清理只作用于**本次运行刚创建的空探针**，不触碰 `$RUN` / `$TMP`（及 gitdir）之外的任何路径，也不涉及他人数据，因此**无需人工确认**、无需 dry-run；越出该范围先停下问用户。

## 2. 用法示例

### 2.1 Shell：写 Markdown 正文再转 JSON（禁 `printf` 拼 JSON）

```bash
# 片段（见 §1）已执行，$RUN 可用
BODY="$RUN/comment-body.md"
cat > "$BODY" <<'EOF'
[Coding Agent] 说明正文...
EOF
jq -Rs '{body: .}' < "$BODY" > "$RUN/comment.json"
grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" \
  --number "$ISSUE_NUMBER" --json @"$RUN/comment.json" --json-out
```

### 2.2 Shell：单文件下载/中间产物

```bash
# 唯一文件名由 mktemp 生成（保留扩展名便于工具识别）
OUT="$(mktemp "$RUN/openapi.XXXXXX.json")" || exit 1
curl -sS --max-time 30 "$SPEC_URL" -o "$OUT"
```

### 2.3 Python：同一语义（`tempfile.mkdtemp` 兜底）

```python
import os, tempfile

tmp = os.environ.get("TASK_TMPDIR") or os.environ.get("SESSION_DIR") or ""
try:
    if tmp:
        os.makedirs(tmp, exist_ok=True)
        probe = os.path.join(tmp, f".grape-write-probe.{os.getpid()}")
        open(probe, "w").close()
        os.remove(probe)
    else:
        raise OSError("no injected temp dir")
except OSError:
    tmp = tempfile.mkdtemp()
run_dir = tempfile.mkdtemp(dir=tmp)
artifact = os.path.join(run_dir, "payload.json")
```

### 2.4 同一任务内并行工具调用

并行写盘时**各开一个 `$RUN`**（片段可重复执行，每次得到不同子目录）：

```bash
RUN_A="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
RUN_B="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
```

## 3. 禁止清单（R2）

- ❌ 固定根字面量：`/tmp/opencode/...`、`/tmp/clone`、`/tmp/work` 等**任何写死根路径**；
- ❌ 把固定根藏在传参里：`--json @/tmp/x.json`、`curl -d @/tmp/x.json`（`@` 后的绝对路径同样是写死根）；
- ❌ 固定根当兜底：`${TMPDIR:-/tmp}`、`os.path.join("/tmp", ...)`、裸引号 `"/tmp"`——不可写就 `mktemp -d`，不要退回共享根；
- ❌ 在共享根上做清理：`rm -rf /tmp/*-gen-*` 会删掉**别的任务**的临时产物，清理只允许在本次运行的 `$RUN` 内；
- ❌ 固定临时文件名：`body.md`、`spec.md`、`req.json`、`a2a.json`、`a2a_*.json`、`comment*.json`、`complete*.json`、`clone`/`clone*`、`pr-body.json`、`pr-desc-body.md` 等；
- ❌ 变量名不是唯一性：`/tmp/${REPO_NAME}.pid` 里虽然带变量，根仍然是共享的——一律换成 `"$RUN/${REPO_NAME}.pid"`；
- ❌ "按 Issue 隔离就安全"的假设：同一 Issue 的并行工具调用同样会互相覆盖，一律走 `$RUN`；
- ✅ 唯一性来源只有两种：`$RUN`（`mktemp -d "$TMP/run.XXXXXX"`）或 `mktemp "$TMP/<prefix>.XXXXXX"`。
- ✅ 唯一的例外是 `mktemp` 模板基址（`/tmp/x-XXXXXX` / `$(mktemp …)`）：名字由 `mktemp` 生成、每次运行唯一；非模板的绝对路径一律禁止。

守卫：`python3 scripts/check_temp_dir_usage.py`（接入 `scripts/run-checks.sh` 的 `temp-dir` 门）；历史债冻结在 `scripts/temp-dir-baseline.txt`（带 owner / expiry）。

## 4. 临时目录语义（R3，必须遵守）

| 性质 | 结论 |
|------|------|
| 归属 | 任务私有：`TASK_TMPDIR` / `SESSION_DIR` 只属于当前任务，其他任务不可见、不可复用 |
| 跨任务可见性 | **不保证**。vod 写的文件 issue / coding 阶段不一定读得到（bwrap / 云沙箱下尤其如此） |
| 生命周期 | **不保证**任务结束后仍存在：会话结束即清理，不得把临时文件当持久存储 |
| 跨阶段 / 跨 Agent 传递 | **只走** Issue 评论、grape API、A2A payload。临时文件不得作为跨阶段数据通道 |
| 幂等 / 重试 | 需要跨唤醒复用的信息必须落到 Issue 评论或平台对象上，不能留在 `$RUN` |

反例（禁止）：在 `$TMP` 下写 `handoff.json`，期待下一个阶段的 Agent 读到；或在评论里引用 `$RUN/xxx` 路径让下一阶段去取。