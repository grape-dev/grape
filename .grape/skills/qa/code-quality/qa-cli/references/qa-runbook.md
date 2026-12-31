# QA-CLI 执行走查表（runbook · Step 1–7）

> 本文件承载 **Step 1–7 执行阶段**；下文引用的 **Step A0–A4 均定义在 `qa-runbook-analysis.md`**，「命令发现降级」与「错误排查速查（含 429 归因报文与重试口径）」均在 `qa-troubleshooting.md`。
> **版本来源（version_source）**：以 `$GRAPE_WORK_BRANCH` 为开发基线；注入副本若与本基线不一致，以基线为准重读（`grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "skills/qa/code-quality/qa-cli/references/qa-runbook.md" --ref "$GRAPE_WORK_BRANCH" --json-out`）。
> ⚠️ **python3 必备、不依赖 jq（#13399）**：本 runbook 全部 JSON 取数均为 `python3 -c 'import json,sys; …'` 等价实现（裸数组/信封两态兼容），可执行块**不含任何 `| jq` 管道**，无 jq 的沙箱照抄不会 rc=127。进 Step 1 前先过前置检查（探测 + 功能探活双检，坏桩也能拦下）：
> ```bash
> { command -v python3 && python3 -c 'import json,sys'; } >/dev/null 2>&1 || { echo "前置检查未通过：python3 缺失或坏桩（本 runbook 不依赖 jq，python3 为唯一 JSON 解析依赖）" >&2; exit 1; }
> ```
> 目的：把 QA Agent 审查 PR 的**每一步要做什么 + 用哪条确切命令**固化下来，Agent **照着执行、不要查 `--help` / `grape commands`**。
> 环境变量可直接使用：`$ISSUE_NUMBER`、`$PR_NUMBER`、`$REPO_FULL_NAME`（owner/repo，**仓库标识的唯一权威**）、`$GRAPE_SCENE_ID`（当前场景）、`$GRAPE_WORK_BRANCH`（目标分支）、`$GRAPE_SESSION_TOKEN`/`$GRAPE_SERVER_URL`（grape 自动读取）；`$REPO_OWNER`/`$REPO_NAME` **注入可能为空或不是仓库属主**，缺失或与 `$REPO_FULL_NAME` 不自洽时**一律取派生值**（见下方派生片段）。`$ACCOUNT` 只是 webhook 触发人 `actor`，**不是 owner，禁止当仓库 owner 传入**。目标合入分支统一解析为 `$WORK_BRANCH`（Step A1 取 PR base，缺省仓库默认分支）。
> **评论前缀硬规**：评论 body 一律以 `[$AGENT_NAME]`（当前 Agent 名）开头；构造 `--json` body 时用双引号使 `$AGENT_NAME` 展开。
> ⚠️ **仓库标识派生（任何 `git-repo`/`issues` 命令之前先执行）**：本 runbook 各步骤是**独立 shell 块**，派生值必须 `export` 才能带进后续块；`REPO_OWNER`/`REPO_NAME` 缺失或与 `REPO_FULL_NAME` 不自洽时按派生值覆盖并告警（自洽值不覆盖）：
> ```bash
> [[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 \"/\"）" >&2; exit 1; }
> { [ -n "${REPO_OWNER:-}" ] && [ "$REPO_OWNER" = "${REPO_FULL_NAME%/*}" ]; } || { echo "WARN: REPO_OWNER=${REPO_OWNER:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_OWNER="${REPO_FULL_NAME%/*}"; }
> { [ -n "${REPO_NAME:-}" ] && [ "$REPO_NAME" = "${REPO_FULL_NAME#*/}" ]; } || { echo "WARN: REPO_NAME=${REPO_NAME:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_NAME="${REPO_FULL_NAME#*/}"; }
> [ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || { echo "前置检查未通过：REPO_OWNER/REPO_NAME 派生结果为空（REPO_FULL_NAME 形如 owner/ 或 /repo）" >&2; exit 1; }
> echo "owner=$REPO_OWNER repo=$REPO_NAME"   # 派生结果自证：应与 REPO_FULL_NAME 一致
> ```
> ```powershell
> # PowerShell：派生并写入进程环境作用域（后续命令生效）
> if ($env:REPO_FULL_NAME -notmatch '/') {
>   Write-Error "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 '/'）"; exit 1
> } else {
>   $p = $env:REPO_FULL_NAME -split '/', 2
>   if (-not $env:REPO_OWNER -or $env:REPO_OWNER -ne $p[0]) { Write-Warning "REPO_OWNER 派生覆盖 → $($p[0])"; $env:REPO_OWNER = $p[0] }
>   if (-not $env:REPO_NAME -or $env:REPO_NAME -ne $p[1]) { Write-Warning "REPO_NAME 派生覆盖 → $($p[1])"; $env:REPO_NAME = $p[1] }
> }
> ```
> 后续步骤可直接照抄 `--owner "$REPO_OWNER" --repo "$REPO_NAME"`（均取派生值）；若在新开的 shell 会话中执行，先重跑本片段再继续。

## 执行（能力项）

### Step 1 · 常规审查（5 轴：正确性/可读性/架构/安全/性能）
```bash
grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out   # 既有行内评论（响应 id 与 note_id 同值，供 update/delete 的 --comment_id 使用）
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out           # 变更文件 + diff（出参为 {_pagination, files} 信封，取值见下方「pulls files 出参口径」）
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out             # PR 详情（head.sha）
```
- **`pulls files` 出参口径（对象信封，勿按平铺数组取数；字段全集与样例见 `references/grape-cli-reference.md`）**：
  `--json-out` 顶层是 `{"_pagination":{...},"files":[...]}`，`files[]` 是变更文件数组（十三键：filename / additions / deletions / sha / patch / diff …），
  逐行 diff 在 `.files[].patch.diff`（`patch` 是对象；`files[].diff` 是整段 diff 字符串）。
  ```bash
  # 出参 = {_pagination, files[]}；取值照抄下面六行（python3 等价实现，无需 jq）
  F() { grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out; }
  F | python3 -c 'import json,sys; d=json.load(sys.stdin); [print(x.get("filename","")) for x in d["files"]]'                                    # 文件名清单（信封态）
  F | python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(x.get("additions",0) for x in d["files"]))'                                # 新增行加总（删除行换 deletions）
  F | python3 -c 'import json,sys; d=json.load(sys.stdin); fs=d if isinstance(d,list) else d.get("files",[]); [print(x.get("filename","")) for x in fs]'   # 两态兼容（0.3.3 裸数组 / 0.3.4+ 信封）
  TARGET_FILE="skills/qa/code-quality/qa-cli/SKILL.md"
  F | python3 -c 'import json,sys; d=json.load(sys.stdin); fs=d if isinstance(d,list) else d.get("files",[]); tf=sys.argv[1]; [print((x.get("patch") or {}).get("diff","")) for x in fs if x.get("filename")==tf]' "$TARGET_FILE"   # 单件 diff：信封态 + 裸数组态通用
  ```
  - ❌ `.[] | .filename`：信封态 `.[]` 只展开出 `_pagination`（对象）与 `files`（数组）两个 value，报 `Cannot index array with string "filename"`。
  - ❌ 裸数组态直接 `.files[]`：报 `Cannot index array with string "files"`。
  - ❌ `(.files // .)[]` **不是**两态通用写法：`//` 只兜 null/false、不兜 error，裸数组态实测 rc=5。加总也别写流式 `.files[].additions | add`（流式输入 `add` 报错），用数组包裹再 `add`。（以上三条为 jq 历史口径坑位，本 runbook 已不依赖 jq，防回退 jq 时复用。）
  - 加总两态兼容写法（python3，与上两行信封态写法互补）：`F | python3 -c 'import json,sys; d=json.load(sys.stdin); fs=d if isinstance(d,list) else d.get("files",[]); print(sum(x.get("additions",0) for x in fs))'`。
  - 实测最小样例（grape 0.3.4 / 契约 v2.3.0a1）：`{"_pagination":{"page":1,"per_page":100,"total_pages":1,"changed_files":3,"has_more":false},"files":[{"filename":"skills/qa/.../SKILL.md","additions":1,"deletions":1,"patch":{"diff":"@@ -1,4 +1,4 @@"}}]}`。
- 对每条既有评论：若问题已修复 → 用 `pulls comments update` 改写为「已修复」结论（契约已支持该命令，勿再假设不存在）。
  - **端点与参数口径**：`PATCH /api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}`；`--comment_id` 用 `comments create` / `comments list` 返回的数字 `note_id`（list 响应中 `id` 与 `note_id` 同值；hex id 也兼容，服务端自动映射回 note_id）；`body` 必填。
  - **update 样例**（body 先落文件 → `--json @{file}` → `--json-out`，长文本免转义）：
    ```bash
    BODY_FILE="$(mktemp -t pr_comment_body.XXXXXX.json)"
    cat > "$BODY_FILE" <<JSON
    {"body":"[$AGENT_NAME] ✅ 已修复：原问题已按当前代码修正"}
    JSON
    grape git-repo pulls comments update --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
      --comment_id "{note_id}" --json @"$BODY_FILE" --json-out
    ```
  - **判定链（必须回读比对，不凭返回值/空体判定成功）**：
    1. update 后执行 `grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out`，回读该评论 `body` 与目标 body 比对；**一致 = 成功**。
    2. 返回 `{}` 或回读 `body` 与目标不一致 = **未落地**（⚠️ **update 返回 `{}` 不得视为成功**）→ 走兜底：`pulls comments delete` 删除该条 → `pulls comments create` 重新发布（复用同一份 body 文件，`[$AGENT_NAME]` 前缀只拼一次，避免重复前缀）：
       ```bash
       grape git-repo pulls comments delete --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --comment_id "{note_id}" --json-out
       grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json @"$BODY_FILE" --json-out
       ```
    3. **兜底 delete 仅允许作用于本 Agent 自己以 `[$AGENT_NAME]` 开头的评论**：删除前先 `comments list` 校验目标评论 body 前缀，前缀不符或无前缀（他人评论）一律不删，改为在汇总评论说明"已在当前 PR 修复"。
- 新问题 → 评论（⚠️ 契约仅支持 `body` 字段，**不支持** `commit_id`/`path`/`position` 行内定位字段，传入会报 `unknown request field(s)`）：
  - **`issue_comment` 触发轮（判据 A 命中）**：新问题评论随审查报告一并落触发 Issue 评论，避免「报告落 Issue、问题评论落 PR」的双通道漂移：
    ```bash
    grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" \
      --json '{"body":"[$AGENT_NAME] 所审 PR #'"$PR_NUMBER"' 🔴 Critical(src/config.py:42)：硬编码密钥，建议使用环境变量"}'
    ```
  - **非 `issue_comment` 触发轮（`pull_request_*` / `a2a_event` 等）**：新问题评论仍发 PR 行内：
    ```bash
    grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
      --json '{"body":"[$AGENT_NAME] 🔴 Critical(src/config.py:42)：硬编码密钥，建议使用环境变量"}'
    ```
  - 行内定位暂不支持：问题位置以 `文件路径:行号` 前缀写进 body（如 `src/config.py:42`）。
  - 既有问题评论的 `update`/`delete` 按该评论**实际所在通道**执行（PR 行内用 `pulls comments update|delete`；Issue 评论用 `issues comments update|delete`），不跨通道改写。
- 记录 Critical/Required 问题摘要供 A2A。
- **评论取窗判据（`git-repo issues comments list`；0.3.4 起支持分页，0.3.3 及以下为固定窗口）**：先 `timeout 20 grape git-repo issues comments list --help` 探测分页能力；**支持 `--page`/`--per_page`（0.3.4 起实测支持，`--per_page` 上限 100）时按页拉全至 `has_more=false`**；不支持时按**固定窗口（实测最近 20 条，不写死条数）**取证并标 `[degraded:comment-window]`，不得把首屏当全量。取窗照抄 `N={issue_number}; O="${REPO_FULL_NAME%%/*}"; R="${REPO_FULL_NAME#*/}"` 后 `grape git-repo issues get --owner "$O" --repo "$R" --number "$N" --json-out > "$RUN/i.json"`；`grape git-repo issues comments list --owner "$O" --repo "$R" --number "$N" --json-out > "$RUN/c.json"`；`python3 -c "import json;t=json.load(open(os.environ['RUN']+'/i.json')).get('comments',0);c=json.load(open(os.environ['RUN']+'/c.json')).get('comments',[]);print('total=%s len=%s diff=%s truncated=%s'%(t,len(c),t-len(c),t>len(c)))"`（`c.json` 是 0.3.4 的**对象信封**原文，必须先取承载键 `.comments` 再取 `len`；直接 `len(信封)` 恒为 6 个键，`truncated` 会系统性误判） → 判定式 `truncated = .comments > len(list)`；实测（检索时点 2026-12-01）grape-skills#5086 `total=8 len=8 diff=0 truncated=False`、grape-skills#5051 `total=11 len=11 truncated=False`、grape-skills#236 `total=168 len=20 diff=148 truncated=True`（超窗截断正例）。样本随评论增长漂移，只作判据演示，不作常量。
- **锚点回读三步（链式应答引旧 comment id 时必做）**：① 取窗并记窗口边界（最旧/最新 comment 的 `id` 与 `created_at`，即上下界）；② 窗口内按 `id` 命中检索——命中 = 可逐字引用；未命中 = **不得**判「不存在」；③ 未命中一律落模板 `unobserved: comment_id={id}（窗口外；最近窗口 {old_id}..{new_id}；检索时点 {ts}；依据：0.3.3 及以下 comments list 无分页/无 get；0.3.4 起可先分页定位）`。
- **两种结论的处置**：`truncated=False` → 窗口即全量，可作完整性依据；`truncated=True` → 窗口外 comment id 的结论行统一标 `[degraded:comment-window]`、逐条回读记录行写 `unobserved: comment_id={id}`（两层分写，不写同一行，不引入第三种命名），唯一替代取证 = 评论正文自述锚点回读 + `issues get` 时间线交叉核对 + 多次取窗按时间切片自比对 + 人工/跨仓出口；**禁止**以邻近序号、正文引用或缺席反推「不存在」；无可信实测时结论行同样标 `[degraded:comment-window]`（写成 unobserved 的只是逐条回读记录行，不是结论行）。
- **两态与发布判据**：`rc=2` + usage 文本（`No such option`）= 参数不存在（不得记「无评论」）；`rc=0` + 可解析且 `.comments` 为空数组 = 窗口内确无评论（才可记「无评论」）。发布成功唯一判据 = `comments create --json-out` 返回的评论 id（去重先按 id 命中判定再判重放）；**不得**以窗口内回读自证（超窗必然假阴性）。`pulls comments list` 在 0.3.3 及以下同为无分页入参（0.3.4 起支持 `--page`/`--per_page`），但 `pulls get` 无评论计数字段、无法复算截断 → 结论行标 `[degraded:comment-window]` 保守处理，不得据窗口内缺注记判「未评论」。

- **文档类五轴口径（仅当 Step A3 判为「纯文档变更」时适用；Step A3 仅引用本块，勿在别处平行定义）**：
  - 正确性 = 事实/术语/引用与当前契约一致（命令名、字段名、行号引用），链接与锚点可达；
  - 可读性 = 结构层级、段落长度、表格与代码块规范、中英混排与标点；
  - 架构 = 与既有设计文档/reference 的边界（不重复、不冲突），落点是否符合 skill 目录约定；
  - 安全 = 不泄露凭据/token/内网地址，示例命令不含真实密钥；
  - 性能 = **不适用（文档类）**；若要写性能结论必须有出处，否则标注 `unobserved`。
  - 可选检查提示（不作阻塞项）：markdown lint（如 `markdownlint` / `npx markdownlint-cli2 "**/*.md"`）与锚点/内部链接可达性检查；**工具未安装 → 显式标注「未观察（unobserved）」，不作为阻塞项、不因此判不通过**（与 Step 4 证据口径一致）。

#### Step 1b · 文档行号引用校验（Step 1 的固定子步骤；纯文档 PR 必跑，任何含 `.md` 改动的 PR 同样必跑）
> 目的：把「Markdown 里所有 `L数字` 形式的行号引用」批量提取后与目标 ref 下被引文件的**实际总行数**逐条比对，替代「QA 自写正则 + 手工抽查」。脚本随技能包交付：`scripts/check_line_refs.py`（python3 单文件、零第三方依赖）。

```bash
# 主路径：以 PR head 的 ref 为基准（越界判定最权威，QA 无需本地检出）
PR_HEAD="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha",""))')"
python3 skills/qa/code-quality/qa-cli/scripts/check_line_refs.py \
  --repo "$REPO_FULL_NAME" --ref "$PR_HEAD" \
  --md skills/qa/code-quality/qa-cli/references/qa-runbook.md [--md {本次改动的其它 .md} ...]
echo "exit=$?"   # 0=全部通过 / 1=存在 Critical·Required（走 Step 5 A2A 打回）/ 2=输入或环境错误（如实说明，不判缺陷）

# 本地自查（改完文档、push 之前；被引文件读本地工作区）
python3 skills/qa/code-quality/qa-cli/scripts/check_line_refs.py --repo-root . --md {本次改动的 .md ...}
```

- **提取形态**：`path:L123` / `path L123` / `[..]（<path>#L123）` 三类；区间 `L123-L130` 首尾各校验一次；`./`、`../` 按文档所在目录解析（普通相对链接在仓库根未命中时回退文档目录）。
- **判定分档**（A3 / 本步 / Step 5 / Step 6 同一口径，SKILL.md 硬规则同款）：

  | 等级 | 判据 | 处置 |
  |------|------|------|
  | `Critical` | 行号 > 该文件实际总行数，或行号 ≤ 0（引用已越界，文档描述必然失真） | 计入缺陷 → Step 5 A2A 打回 |
  | `Required` | 被引文件在目标 ref 不存在（悬空引用） | 计入缺陷 → Step 5 A2A 打回 |
  | `Info` | 行号在范围内 → 脚本输出该行原文 | **人工核语义**：与引用描述不符 → `Required`/建议（脚本不自动判语义） |
  | `Downgrade` | 引用目标不在本仓范围（外部 URL / 跨仓限定 / 相对路径越出仓根） | 降级标注，**不计缺陷** |
  | `Unbound` | 无路径的裸 `L数字` | 仅计数，**不判缺陷** |

- **行数基准（硬口径，禁用 `--raw | wc -l`）**：`grape git-repo contents --json-out` 解 base64 后按 `count("\n") + 末行无换行补 1` 计数。实测同一口径下 `references/findings-format.md@weekly-11-zhn` 为 **46 行**，而 `wc -l` 只数到 **45**（无尾换行的末行被少算）；`--raw` 侧另在 #4182 观测到返回体被追加末尾换行导致**虚增 1 行**——两向偏差都不可信，脚本与该公式同源，不受版本行为漂移影响。
- **示例块豁免**：围栏 info 串含 `line-refs-ignore` 的整段跳过（本段输出样例即用此标记，避免文档自我命中）。
- **真实输出样例**（`--ref weekly-11-zhn`，输入 = 越界 + 悬空 + 范围内 + 外链 + 跨仓 + 裸行号各一条，退出码 `1`）：

```text line-refs-ignore
### 文档行号引用校验
行数基准: content.count("\n") + 无尾换行补 1（禁用 `--raw | wc -l`，#4182 口径）
被引文件来源: ref=weekly-11-zhn (grape git-repo contents --json-out)

| 引用原文 | 被引路径 | 行号 | 实际行数 | 等级 | 说明 |
|---|---|---|---|---|---|
| `skills/qa/code-quality/qa-cli/references/findings-format.md…` | skills/qa/code-quality/qa-cli/references/findings-format.md | 9999 | 46 | Critical | 越界：9999 > 文件实际 46 行 |
| `skills/qa/nope/missing.md:L5` | skills/qa/nope/missing.md | 5 | - | Required | 悬空引用：目标文件在 weekly-11-zhn 不存在 |
| `skills/qa/code-quality/qa-cli/references/findings-format.md…` | skills/qa/code-quality/qa-cli/references/findings-format.md | 1 | 46 | Info | 待核语义 → # 发现输出契约（Findings Format） |
| `](https://example.com/x.md#L99)` | https://example.com/x.md | 99 | - | Downgrade | 外部链接（仓库外，不计缺陷） |
| `other-org/other-repo:lib/x.py:L9` | lib/x.py | 9 | - | Downgrade | 跨仓引用 other-org/other-repo（不在本仓范围，不计缺陷） |

汇总: 引用 5 条（另未绑定裸行号 1 条，仅计数） / Critical 1 / Required 1 / 降级 2 / 待人工核语义 1
结论: ❌ 需修改（Critical 1 条、Required 1 条，须修正后重扫）
```

- **全部引用都判 `Required` 时先别判缺陷**：核对 `--ref` 是否有效（ref 写错会让所有被引文件"不存在"），再判。
- **本仓脚本自测**（仅在改**本仓** qa-cli 脚本时跑；与「被审目标仓门禁」是两件事，勿混为一谈）：`python3 -m unittest discover -s skills/qa/code-quality/qa-cli/scripts/tests`。本仓 `scripts/run-checks.sh` 存在时随其进 CI 门禁；否则随本仓组成门禁（lint / `scripts/check-arch.py` / `scripts/check-openapi-endpoints.py` / 相关 pytest）执行。
- **被审目标仓门禁**（被审仓库自身声明的机器门禁，不是本仓自测）：一律按仓探测入口——① `scripts/run-checks.sh` ② `scripts/check-all.sh` ③ 组成门禁（lint + 架构/契约检查 + 相关 pytest）④ 均无记 `unobserved（仓库未声明机器门禁）`；顺序与命令见 `references/worktree-absent-fallback.md` §2.1，与 grape-skill-validator Step 3.5 同口径。

### Step 2 · Skill 审查（仅 PR 改 `skills/` 下的代码/配置类文件；纯文档变更不触发）
按 `references/skill-review-and-quality.md` 审查格式规范/完整性/引用路径/兼容性，发现问题按 Step 1 格式评论（定位以 文件路径:行号 写进 body）。

### Step 3 · IaC 审查（仅 PR 含 IaC 文件；纯文档变更不触发）
按表扫描：K8s（特权容器/hostPath/securityContext/runAsRoot）、Terraform（开放 bucket/ingress 0.0.0.0/0/硬编码凭据）、Dockerfile（FROM latest/ADD/root）、Helm（敏感默认/RBAC/拉取策略）。发现问题按 Step 1 格式评论。

### Step 4 · 工作流审查（Agent Work Loop 五维：任务理解/受控执行/变更验证/可靠交付/经验沉淀）
```bash
# ① 基线分支自足：Step A1 已解析 $WORK_BRANCH；本块可独立执行，故先兜底到注入的 $GRAPE_WORK_BRANCH
WORK_BRANCH="${WORK_BRANCH:-${GRAPE_WORK_BRANCH:-}}"; : "${WORK_BRANCH:?未设置 WORK_BRANCH/GRAPE_WORK_BRANCH（Step A1 未执行且平台未注入）}"

# ② 代码根（子目录布局仓）：$SRC_ROOT 显式优先 → 取 PR 改动文件目录逐级上溯探测包根标记 SKILL.md 再 AGENTS.md
#    → 兜底 "."（仓根）。本仓根与 skills/qa/code-quality/qa-cli 下均无 AGENTS.md（404），故 SKILL.md 为主标记；
#    tree 只出仓根单层、无 --path，仅作兜底。
F() { grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out; }
if [ -z "${SRC_ROOT:-}" ]; then
  while IFS= read -r f; do d="$(dirname "$f")"
    while [ "$d" != "." ] && [ "$d" != "/" ]; do
      for m in SKILL.md AGENTS.md; do
        grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$d/$m" --ref "$WORK_BRANCH" --json-out >/dev/null 2>&1 && { SRC_ROOT="$d"; break 2; }
      done
      d="$(dirname "$d")"
    done
    [ -n "${SRC_ROOT:-}" ] && break
  done < <(F 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); fs=d if isinstance(d,list) else d.get("files",[]); [print(x.get("filename","")) for x in fs]')
fi
SRC_ROOT="${SRC_ROOT:-.}"; echo "SRC_ROOT=$SRC_ROOT（代码根；下列路径以此前缀拼接）"

# ③ 五维取证：每条 contents 均锚定 --ref "$WORK_BRANCH"；404/空 → 显式 absent，unobserved（命令原文），不静默跳过
probe() { local p="$1" why="$2" out; out="$(grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "$p" --ref "$WORK_BRANCH" --raw 2>&1)" \
  || { printf 'absent，unobserved（命令原文：grape git-repo contents --owner %s --repo %s --path %s --ref %s --raw）→ %s\n' "$REPO_OWNER" "$REPO_NAME" "$p" "$WORK_BRANCH" "$why"; return 0; }
  printf '%s\n' "$out"; }
grape git-repo tree --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$WORK_BRANCH" --depth single --json-out   # 目录树（兜底定位；$WORK_BRANCH 见 Step A1）
probe "${SRC_ROOT:+$SRC_ROOT/}AGENTS.md" 任务理解/受控执行
probe "${SRC_ROOT:+$SRC_ROOT/}spec" 任务理解
probe "${SRC_ROOT:+$SRC_ROOT/}tests" 变更验证
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path .github/workflows --ref "$WORK_BRANCH" --json-out   # CI 工作流定义（仓根固定路径；隐藏目录 404 见下 ②）
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out                     # 审查/合并记录
# CI 状态取证三档降级（checks list --ref → 工作流定义 → 本工位复算；前档命中即停，完整脚本与证据标注见 qa-troubleshooting.md「CI 取证三档降级」）
HEAD_SHA="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha",""))')"
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
# ↑ 同为信封 {_pagination, files}，取值与两态写法见 Step 1「pulls files 出参口径」；勿按平铺数组取 .filename
```
- **路径口径（子目录布局仓可跑）**：`AGENTS.md`/`spec`/`tests` 一律按 `$SRC_ROOT` 前缀拼接后取；不存在不得当作「无此实践」——每条失败分支必须落 `absent，unobserved（命令原文：…）`，命令原文照抄实际执行行（含 `--ref "$WORK_BRANCH"`），不得静默跳过、不得推断评分。
- 证据来源标注 **observed / unobserved**；未观察显式标注、不得推断/评分。
- ⚠️ **CI 取证硬口径（三档，按序，前档命中即停）**：① `checks list --ref "$HEAD_SHA"`（`total_count>0` 记 `CI 门禁 observed（证据=checks list --ref，N 项）`；命中即止，不进 ②③）；② `total_count=0`（`checks-empty`）/ 通道不可读 → 取工作流定义（`.github/workflows`；隐藏目录 `contents` 404 时先 `tree --depth single` 证明存在，再逐层取；结论记 `evidence=workflow-file`，**不等于 CI 通过**）；③ 仍无 → 在本工位物化 PR head 后按仓门禁入口复算（`scripts/run-checks.sh` → `scripts/check-all.sh` → 组成门禁），结论记 `evidence=local-recompute({cmd},rc={n})`。三档都不可用才写 `CI 门禁 unobserved（原因：{code}）`，原因码闭集 `empty`/`404`/`403`/`checks-empty`/`checks-unreadable`/`workflow-unreadable`/`materialize-failed`。
- **结论必须带证据来源**：任一 CI 结论行都写 `CI 门禁 {observed|unobserved}（证据={checks:N|workflow-file|local-recompute:cmd,rc=N|无}；原因={code|->）`；PR 评论/commit message 的 CI 说法仅作参考性证据，不得升级为 observed、不得据此判「CI 通过」；`local-recompute`/workflow 文件只证明「本工位复算结果/门禁定义」，不冒充平台 CI 观测。红线：不得把通道失败写成 CI 通过、不得编造，unobserved ≠「没有 CI」。
- 发现按 `references/findings-format.md` 契约记录（维度/证据/严重度/影响/修复/验收）。
### Step 4a · 变更验证 · 按 PR head 复跑仓库自带测试
> 复用 `$HEAD_SHA`（`pulls get` 的 `head.sha`，禁 `$WORK_BRANCH` HEAD 冒充、禁 `git checkout`），逐文件 `contents --ref "$HEAD_SHA" --raw` 落地任务私有 `$REPRO_DIR` 后跑受检仓库自带入口（`scripts/run-checks.sh` → `scripts/check-all.sh`），结束 `rm -rf "$REPRO_DIR"`；属合法取证，五档 `unobserved` 降级不判失败，完整脚本与降级表见 `references/qa-pr-head-repro.md`。
### Step 4b · 复跑命令核对（claim 复跑前置）
> 复跑脚本与路径（`scripts/foreign_table_refs.py`、`configs/table_ownership.json`、`docs/weekly-11/foreign-refs-allowlist.csv`）位于**受检仓库**，须在其工作目录执行；本仓不含这些文件，不要在本仓照抄。
> PR 自述/历史报告里的复跑命令是 **claim**，不是已执行证据：先与脚本 `--help` 核对，再写入/执行。

**规则**
1. **先核对再执行**：自述/清单里的复跑命令，执行前先 `python3 {script} --help` 核对子命令与**必填参数**；`--check` 不是独立命令，必须同时给出归属来源。
2. **`--owner-json` 与 `--owner` 为互斥必填组**（二选一）：离线/CI 口径**必须**用 `--owner-json configs/table_ownership.json`；`--owner` 是 TSV 解析器（`schema{TAB}table`），喂 JSON 会解析出空归属 → **假绿灯**。
3. **首跑/基线缺失先确认 `--baseline` 路径存在**（如 `docs/weekly-11/foreign-refs-allowlist.csv`）；基线不存在时先盘点生成，再跑棘轮守卫。
4. **脚本/路径 404 或参数报错**（如 `one of the arguments --owner --owner-json is required`）→ 记 `unobserved`，不得按自述判「已复跑通过」。

**完整命令（受检仓库根目录执行，可照抄）**
```bash
# ① 盘点：输出归属矩阵（离线口径，--owner-json）
python3 scripts/foreign_table_refs.py --owner-json configs/table_ownership.json --out "$RUN/matrix.csv"

# ② 棘轮守卫：与基线比对，新增外部表引用即失败
python3 scripts/foreign_table_refs.py --owner-json configs/table_ownership.json --baseline docs/weekly-11/foreign-refs-allowlist.csv --check
```
- 常见错误：只写 `--check` 而不带 `--owner-json`/`--owner` → 缺必填参数直接报错；`--owner-json` 传 TSV、或 `--owner` 传 JSON → 解析出空归属，命令"通过"但实际未验证任何归属（假绿灯）。

### Step 5 · A2A 通知 coding（有 Critical/Required 问题需修改时）
> ⚠️ 交办前先取当前场景 nodes 并校验含 `coding` 节点，命中才交办；场景未注入且默认链路含 coding → 用默认 `coding`。
> ⚠️ **与 Step 1b 的分档联动（只认 Critical/Required）**：文档行号引用校验的命中项按等级并入本步判据——仅 `Critical`（越界 / ≤0）与 `Required`（悬空 / 语义不符改判）触发 A2A 打回；`Downgrade`（外部 URL / 跨仓 / 仓根外）与 `Unbound`（无路径裸行号）**不计缺陷、不触发 A2A**；`Info` 行仅在人工核语义不符时按 `Required`/建议计入。
```bash
echo "scene_id=${GRAPE_SCENE_ID:+set}"
# 场景 ID 非空时：取场景 nodes（带 --repo）→ 解析可解析且 scope_check.ok 的 coding 节点
SCENE_NODES="$(grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER" --json-out 2>/dev/null)"
echo "scene_agents: $(echo "$SCENE_NODES" | python3 -c 'import json,sys; d=json.load(sys.stdin); ns=d.get("nodes") or []; t=[n.get("tag") for n in ns if n.get("tag")]; s=[n.get("skill") for n in ns if n.get("skill")]; print(",".join(sorted(set(t if t else s))))' 2>/dev/null)"
if echo "$SCENE_NODES" | python3 -c 'import json,sys; a="coding"; d=json.load(sys.stdin); hit=[n for n in d.get("nodes") or [] if ((n.get("tag") or "").lower().startswith(a) or (n.get("skill") or "").lower().startswith(a)) and n.get("resolvable") is True and ((n.get("scope_check") or {}).get("ok") is True)]; sys.exit(0 if hit else 1)' >/dev/null 2>&1; then
  echo "OK: scene contains resolvable+scope-ok coding node → 可 A2A coding"
else
  echo "BLOCK: scene (id=$GRAPE_SCENE_ID) 无可解析且 scope 校验通过的 coding 节点 → 不发起 coding A2A"
fi
```
- **命中 coding 节点 / 场景未注入** → 发起 A2A（**前置必做**：先调用 `grape issues qa-conclusion` 登记 QA 结论（门禁校验的是**当前 qa 事件**的结构化 verdict：登记成功、或该事件已产出 verdict 才算满足；当前 qa 事件仍 running / 尚无结构化 verdict 时 handoff 返回 rc=1 `Error: a2a handoff failed: qa_verdict_inconclusive`）；`verdict` 取 `pass`（审查通过）/`fail`（打回修改）/`clear`（清除登记），body 字段 `verdict`/`pr_number`（整数，无 PR 传 0）/`reason`，`--issue_id` 用 `$ISSUE_ID` 非 `$ISSUE_NUMBER`；交办 sre 改用 `verdict=pass`）：
```bash
grape issues qa-conclusion --issue_id "$ISSUE_ID" --json '{"verdict":"fail","pr_number":'"${PR_NUMBER:-0}"',"reason":"PR #'"${PR_NUMBER:-0}"' 审查发现问题需修改"}' --json-out
grape a2a handoff --json '{"agent":"coding","payload":{"repository":"'"$REPO_FULL_NAME"'","account":"'"$ACCOUNT"'","issue_number":"'"$ISSUE_NUMBER"'","pr_number":"'"$PR_NUMBER"'","context":"PR #'"$PR_NUMBER"' 审查发现问题需要修改：'"$REVIEW_SUMMARY"'"}}' --json-out
```
- ⚠️ **`qa_verdict_inconclusive` 门禁**：当前 qa 事件尚无结构化 verdict 时，`grape a2a handoff` 返回 rc=1 `Error: a2a handoff failed: qa_verdict_inconclusive`——不重试（同参 / 换 agent / 换幂等键均无效），按路径 B 轻量交棒（Step 6 照常发结论评论 → Step 7 `tasks complete` 传 `"verdict":"fail"` 与 `"next_hop":"coding"`）；两条路径（A 直接 handoff / B 轻量交棒，单轮择一禁双发）与回读见 `references/qa-verdict-handoff.md`。
- ⚠️ `issue_number` 必填，`pr_number` 填 PR 编号，禁止混用；无法确定 issue_number 则不调 A2A，在评论说明。
- **PR 订阅无关联 Issue → 跳过 A2A + 固定回执（本块只补回执，不改 Step A0b）**：
  - **触发**：`issue_number` 无法确定（PR 订阅事件 / `pull_request_updated` / `push` / `note_hook_pr` 等）→ **不调 `a2a handoff`、不置 pending-review**。
  - **固定回执四要素**（在 PR 线程发一条，`[QA Agent]` 开头）：① 事件名（如 `pull_request_updated`）；② 跳过码 `skip_reason=pr_subscription_a2a_disabled`（**回执级标签，非平台枚举**）；③ 未发起的动作（A2A 交办 / pending-review）；④ 审查结论落点（PR 评论 + Step 7 `tasks complete`）。
  - **发前查重**：`grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out`；同 PR 同事件同码已存在 → 跳过；发布后回读评论 id。
  - **不得宣称已交办**：`tasks complete` 的 `artifacts` 只列 PR 评论 id（无 A2A seq），`next_step=reply_comment`。
  - **不新增计数**：回执预算 / `terminus` 仍由 `qa-runbook-analysis.md` 的 Step A0b 统一裁决（`receipts ≤ 2` / `terminus ≤ 1`）；本块只回引，不改其判据与定义。
- **A2A 编号核验（handoff 成功后）**：`grape a2a status --repository "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER" --json-out` 取 `found`/`events[].seq` → `grape events detail --seq {seq} --json-out` 复核事件详情。⚠️ `events detail` **仅接受 `--seq`**（事件台账主键口径），无 `--event_id` 参数——报 `No such option '--event_id'` 是参数名写错，**不代表事件不存在**，不得据此误判 404/不可复核。
- **场景无 `coding` 节点（BLOCK）** → **不发起 coding A2A**：汇总评论措辞温和面向用户，说明"审查已完成，但由于当前开发流水线未配置 **coding Agent**，本次未发起修改 A2A；待你确认/配置该环节后，再进行下一步动作"；`next_step` 用 `reply_comment`。**禁止用"平台返回 skipped / not_in_scene / 请人工确认节点可用性"这类疑似 bug 的硬措辞，也不要暴露 scene id / 场景内部节点信息给用户。**

### Step 5c · downstream_running→queue 回读与 409/active_dispatch 分诊（A2A 返回后必做）
| 判定（downstream 读回证据） | 动作 | 留痕 |
|---|---|---|
| `queued` 已排队（`handoff_result=queued` 或队列态 `queued`） | 不重投、不 force，等待下游消费 | `actions` 记 `queue: queued` + `idempotency_key` |
| `running` 下游在跑（队列/事件态 `downstream_running`） | 不重复派发，同 key 等待，评论说明处理中 | 记 `downstream_running` + 事件 `seq` |
| `completed` 已消费（产出物存在） | 不重投，转收尾或下一节点 | 记产出物 + 事件 `seq` |
| `failed` 无产出 | 同 key 重投 **一次**（head 变按轮次换 key），仍失败转人工 | 记失败原因 + 重投次数 |

| 409 形态（响应 `detail`） | 判定 | 动作 | 留痕 |
|---|---|---|---|
| `active_dispatch` | 目标已有活跃派发（下游在跑） | 不重发；`a2a status --repository "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER"` 回读，等消费或过期再投 | 记 `active_dispatch` + 目标 agent + `seq` |
| `idempotency_in_flight` | 同一幂等键在飞（同轮重投） | 保持原 key 等待，跨轮/新 head 才换 | 记 key + `in_flight` |
| 目标单≠当前单 | 跨单一致性断言 | 需落他单则 `allow_cross_issue:true` 重发 ≤1 次，否则不投 | 记 `detail` 成因 |
| 无 `detail`/不可分诊 | 未知冲突 | 不盲重试，评论说明转人工 | 记 `409 unresolved` |
> 与既有 405/422 排障条目并列：405 属 PR 评论端点降级、422 属请求体字段缺失，各自按原条目处置；本表只分诊 409/queue，不覆盖、不互相替代。

### Step 5b · 评审 revise 归因与落点回写（结论为需修改时必做）
> 目的：每条 Critical/Required 发现都要能回答「问题 → 文件:行 → 写到哪里」，避免「评论说有问题、仓库清单无人回写」。
- **归因三要素（逐 finding，缺一不可）**：① 问题 = finding id + 严重度 + 证据原文（Step 1 / Step 1b 取证）；② 落点 = `文件:行`（以 PR head 的 diff/hunk 为准，文档用 Step 1b 行号引用）；③ 回写位置 = PR 评论 / 关联 Issue 评论 / A2A `context` / 仓库定义的回写区，四者至少命中其一并在报告列出。
- **仓库回写区（先读后写，不杜撰）**：先读 `AGENTS.md`、仓库声明的 review/analysis-qa 清单（如 `.grape/`、`docs/` 下的避坑区/revise 清单）；命中「避坑区 / revise 清单」→ 按仓库枚举追加一条「待推行」（`finding_fp = sha256(file:line + 归一正文)[:8]` 去重）；未定义该区 → 在评论与 A2A 明示「仓库未定义回写区，落点=PR 评论 + A2A context」，**不得**自造区名或写无关文件。
- **复审回填**：同一 finding 已修复（复审 pass）→ 在定义区把状态从「待推行」回填为「已修复」，并回读确认；同一 `finding_fp` 只写一次（已存在则 update，不新增重复条目）。
- **验收判据**：报告「revise 归因」小节列全每条 Critical/Required 的三要素；复审 pass 时定义区状态位已回填（无定义区则写明替代落点）。

### Step 5.7 · 报告发布与单槽断言（post_pr_report.sh）
> 汇总审查报告统一用 `scripts/post_pr_report.sh` 发布为同一 PR 的**单槽**评论（marker `[QA Agent] 🧪`）；只走 grape CLI，临时文件写 `$RUN/...`，不直连平台 HTTP API。
> ⚠️ **触发轮分流（与 Step 6 同源，禁止双通道重复发布）**：`issue_comment` 触发轮（Step A0 判据 A 命中）**不适用本节的 PR 单槽发布**——审查报告改按 Step 6「`issue_comment` 触发轮分支」发至触发 Issue 评论（唯一主通道），本节脚本与 PR 行内单槽对其一律跳过；同一轮只能在「本节 PR 单槽」与「Step 6 Issue 主回执」之间二选一。非 `issue_comment` 触发轮（`pull_request_*` / `a2a_event` 等）仍以本节脚本为唯一 PR 单槽发布通道。
```bash
# body 从 stdin 传入；--archive-note 追加「报告已存归档仓：{note}」
printf '%s\n' "$REPORT_BODY" | bash skills/qa/code-quality/qa-cli/scripts/post_pr_report.sh --repo "$REPO_FULL_NAME" --pr "$PR_NUMBER" --archive-note "{归档路径}"
bash skills/qa/code-quality/qa-cli/scripts/post_pr_report.sh --self-check   # 0/1/2 条三种构造断言
```
- 单槽：命中 1 条 → PATCH 更新；0 条 → 新建；>1 条 → 更新最早一条并告警（不删除既有评论）。
- **报告正文必含主判据**：`review_head_sha={sha8}`（取 Step A2 `NEW_HEAD` 前 8 位）；正文缺失时 `post_pr_report.sh` 从 `pulls get` 的 `head.sha` 注入，注入失败即 fail-loud，发送前校验存在。
- fail-loud：token 缺失 / 定位失败 / PATCH 非 2xx / 回读未命中 → stderr 告警且非 0 退出，不新增第二条评论；`--dry-run` 仅预览动作。
- **发布前一致性重读**：`grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out` 取 `head.sha`/`base.sha`，与 Step A2 解析的 `NEW_HEAD` 比对；不一致回 Step A2 重解析（不得用旧 head 发布）。
- 405：`pulls comments create` 由 CLI 自动回退 Issue 通道；仍失败按 Step 6 降级口径处理，审查结论不得丢。

### Step 6 · 评论回复（⚠️ 所有能力项执行完毕最后统一发，不得中间单独发）

> ⚠️ **结论出口单一（B5）**：审查/整改结论一律以评论承载，**不得改写 Issue 正文或原始需求描述**；确需变更需求只在评论中提出建议，由人工决定。Issue 正文是原始输入，只读引用、不写回。

> ⚠️ **读命令 429/读抖动同值重试口径（只读，写命令禁止盲重试）**：`pulls get` / `pulls files` / `pulls comments list` / `issues get` / `git-repo issues comments list` / `commits` / `branches` / `contents` / `tree` / `events list|detail` 等**幂等只读**命令遇 `HTTP 429` 或读抖动超时，可按**同值**（同一 owner/repo/number/ref，不改参数）重试，退避梯度 `1s → 2s → 4s`（带随机抖动，最多 3 次）；响应含 `Retry-After` 时按该值等待。**技能读端点 404↔200 抖动**同属只读抖动：同值重试并以**结果指纹比对**（同一 `--json-out` 出参关键字段串联哈希，如 `state|head.sha|total_count`）确认读数已稳定，指纹一致且非 404 才取证完成；3 次退避后仍未稳定或仍 404 → 标 `[degraded:404-200-jitter]` 记 `unobserved(404↔200-jitter)`，**不判「对象不存在」**。写命令（`comments create|update|delete`、`pulls merge`、`a2a handoff`、`tasks complete`、`pending-review` / `review-pass` / `review-reject`、`feedback submit`、`issues update`）**不得**盲重试——429/超时后先只读回读判定是否已落地，再决定补发。判据与降频写法见 `qa-troubleshooting.md`「429 / 读抖动重试口径」。归因判据（上游配额报文原文）与影响面边界同 `qa-troubleshooting.md` 速查表 429 行，不得另设退避参数（全仓唯一一套 `1s→2s→4s`）。
- ① **唯一折叠出口**：Step A0b 判定 `folded=true`（任一 `reason`）→ **不调** `pulls comments create` / `git-repo issues comments create`、**不置** pending-review、**不 A2A**；直接跳 Step 7，并在 `actions` 记 `A0b 折叠：reason={reason} key={sha8}`。折叠轮**不违反**「所有评论统一在最后发送」硬规则（折叠轮 0 次 comments create / 0 次 pending-review / 0 次 A2A）。**同状态回执止链与之同一出口、不另立键集**：同一来件 `comment_id` 只回一条（Step A0 幂等闸命中 → 0 评论）；同状态锚点重投（`head_sha`/`conclusion_fp` 不变且无新证据）按 A0b 档 2/3 折叠；同一串 `receipts ≤ 2`、`terminus ≤ 1`，置 `terminus=true` 后同串来件一律静默（0 评论 / 0 A2A / 不 awaiting-input），`next_step=done`，止链轮不索取对方再确认。
> ⚠️ **评论事件会把 Issue 任务态从 `pending_review` 打回 `active`（发评论后必须复核）**：`pulls comments create`（含 405 降级到 `grape git-repo issues comments create`）都会产生评论事件，实测该事件会把已置的 `pending_review` 打回 `active`。因此 **Step 6 只发评论、不在此处置点**；发完后必须用 `grape issues status get --issue_id` 复核任务态，`status=active` 则由 Step 6b 重新置 `pending-review`。**顺序固定：先评论（Step 6）→ 复核 status → 再置点（Step 6b）**，禁止先置点后发评论（评论会把点打回 `active`）。

- **`issue_comment` 触发轮分支（Step A0 判据 A 命中）——主通道固定为触发 Issue 评论**：`issue_comment` 触发、经 Step A0 判据 A 解析出 open PR 的复审轮，审查报告**只发触发事件的 Issue 评论**，不走下方 PR 行内主模板；PR 行内评论降为旁路（仅 Issue 通道不可用时降级）。
  ```bash
  # 主通道：Issue 评论（body 首行标注所审 PR 编号 + 引用触发评论）
  RESP="$(grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" \
    --json '{"body":"[$AGENT_NAME] 所审 PR #'"$PR_NUMBER"' 审查报告\n\n> 引用触发评论：comment_id={触发评论 id}｜{原评论摘要}\n\n{审查报告正文}"}' --json-out)"
  COMMENT_ID="$(printf '%s' "$RESP" | python3 -c 'import json,sys; d=json.load(sys.stdin); v=d.get("id"); print(v if v is not None else "")')"
  echo "comment_id=${COMMENT_ID:-MISSING} location=issue#$ISSUE_NUMBER"
  ```
  - **成功判据**：与下方 PR 通道一致——`create --json-out` 返回**非空 `id`**（主判据）；`git-repo issues comments list` / `issues get` 的 `comments` 计数仅在评论总数不足一页时作辅助交叉核对，不作唯一判据。
  - **405/不可写降级（禁止盲目二次写入）**：`grape git-repo issues comments create` 返回 405 或权限不可写 → 先只读回读（`git-repo issues comments list` + `issues get` 的 `comments` 计数）确认本次 Issue 回执确实未落地；确认未落地后**不得**直接改发 PR 行内——`pulls comments create` 在同域 405 场景会被 CLI 自动回退到**同一**不可写 Issue 通道（口径见 Step 5.7 与下方 405 条目），「降级发至 PR #N」不成立且可能重复投递。处置二选一：① `$ISSUE_NUMBER` 非空（无独立可写 PR 通道）→ **放弃第二次写入**，把完整审查结论写入 Step 7 `result_text`/`conclusion`，并在 `actions` 标 `degraded:issue-comment-405`；② 仅当 `$ISSUE_NUMBER` 为空（无触发 Issue，PR 是唯一通道）或经只读探测确认 PR 评论端点与 Issue 通道不同域且可写时，才补发一次 PR 行内（body 注明降级原因与所审 PR 编号，成功判据同为 create 非空 `id`）。
  - **单轮唯一主回执**：本分支与下方 PR 主模板二选一，同一报告不得双通道重复发布；`issue_comment` 触发轮一律以本分支为准（回执落点 `location=issue#$ISSUE_NUMBER`）。
  - **报告正文规范同源（必含）**：本分支的 Issue 报告 body 与下方 PR 主模板共用同一正文契约——以 `[$AGENT_NAME]` 开头、按「输出规范」逐节组织、含固定小节 `### 文档行号引用校验`（本次改动含 `.md` 时）、发送前过「输出自检」；换通道不豁免任一自检项。
- **PR 触发轮主模板（`pull_request_*` / `a2a_event` 等非 `issue_comment` 触发轮；`issue_comment` 触发轮走上分支，不用本模板）**：
```bash
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
  --json '{"body":"[$AGENT_NAME] 审查报告\n\n## 配置检查\n- ✅ Title：通过\n...\n## 代码审查\n✅ 通过\n\n## 工作流审查\n⚠️ 2 项发现（见下）\n\n## 安全扫描\n✅ 安全\n\n## 合并检查\n⚠️ CI 门禁 unobserved（证据=无；原因：checks-unreadable）"}' --json-out
```
- body 以 `[$AGENT_NAME]` 开头；按「输出规范」逐节组织；全部通过则评论「审查通过，所有检查项均正常」。
- **固定小节 `### 文档行号引用校验`（本次改动含 `.md` 时必含，尤其纯文档 PR）**：内容为 Step 1b 的命中清单（引用原文 / 被引路径 / 行号 / 实际行数 / 等级），全部通过则写 `✅ 全部通过（N 条引用）`；降级项与裸行号只作计数说明，不计缺陷。该小节缺失按「审查未完成」处理，由下方「输出自检」拦下（Step A3 / Step 1b / 本步三处口径一致）。
- **发帖后复核（必做；主判据 = `comments create` 返回的非空 `id`）**：`pulls comments list` / `git-repo issues comments list` 在 0.3.3 及以下为**固定窗口（实测最近 20 条左右）**、无 `--page`/`--per_page`，0.3.4 起实测支持 `--page`/`--per_page`（`--per_page` 上限 100）。复核前先 `timeout 20 grape git-repo {issues|pulls} comments list --help` 探测：支持分页则按页读回，不支持则只作**窗口内辅助交叉核对**、**不得**以首屏缺注记判发布失败，也**不得**在参数不存在时重试分页参数。发布与复核按 ①②③ 一次完成；同一序列对 Step 1 的新问题评论发布同样适用，但 `issue_comment` 触发轮的问题评论按 Step 1「新问题 → 评论」的触发轮分支改落 `grape git-repo issues comments create --number "$ISSUE_NUMBER"`，其余（含 405 降级、非空 `id` 判据）不变：
  ```bash
  # --- 临时目录统一片段（仓库根 references/temp-dir-snippet.md）---
  TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"
  [ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
  mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
  if ! ( : > "$TMP/.grape-write-probe.$$" ) 2>/dev/null; then
    TMP="$(mktemp -d)" || exit 1
  fi
  rm -f "$TMP/.grape-write-probe.$$" 2>/dev/null
  RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
  # --- 片段结束：后续临时文件一律写 "$RUN/..."（禁止写死 /tmp 或固定文件名）---
  # ① 发布并落凭证：成功判据 = 2xx 且 --json-out 响应 id 非空
  grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
    --json '{"body":"[$AGENT_NAME] ..."}' --json-out > "$RUN/qa-comment-created.json"
  COMMENT_ID="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); v=d.get("id"); print(v if v is not None else "")' "$RUN/qa-comment-created.json")"
  echo "comment_id=${COMMENT_ID:-MISSING}"   # 为空 → 按「错误排查速查」定位，不做 list 读回试错
  # ② 辅助交叉核对（仅当评论总数明显不足一页时）：list 出参中应能命中该 id
  grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
  # ③ 评论数 ≥20（list 读不回新评论属预期，不是失败）：主判据仍是 create 返回的 id；Issue 评论可加 issues get 的 comments 计数作旁证
  grape git-repo issues get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out   # .comments = Issue 评论总数（不含 PR 行内评论）
  ```
  - **判据口径**：主判据 = `create` 返回的非空 `id`；`comments list` 仅在「评论总数 < 一页」时作辅助断言（交叉核对，**不作**唯一判据）；总数 ≥20 时以 `create id`（Issue 评论再加 `issues get` 的 `comments` 计数）作替代证据，不重试分页参数、不判发布失败。
  - **复核结论去向**：写进汇总评论 / `tasks complete`：`comment id=XXXX`（取自 create 响应，不用 list 序号或本地计数）。
- **发布前一致性断言（发评论前逐条自查；口径同 `issue-cli` runbook Step 6「跨单留痕分支」）**：
  - ① **放行开关**：结论确需落关联单（同一修复点 / 同族 / 明确回链）时，在同一次 payload 加 `"allow_cross_issue": true` 放行，**不换命令、不绕行**；同端点 409 另有 `idempotency_in_flight`（同一幂等键在飞）→ 换**新幂等键**重试，不适用本开关。
  - ② **409 处置**：发布前拦截=未写入，先按响应 `detail` 区分成因——目标单≠任务单→按①放行重发 **≤1 次**，`idempotency_in_flight`→换新幂等键；仍 409 → 结论完整落 `tasks complete`（`result_text`/`conclusion`）并按 `grape git-repo issues comments create` 降级，**不丢结论、不盲目重试**。
  - ③ **排障指向**：「疑似暂存文件被其他会话覆写」**非根因**；排查方向是 `--number` 目标单是否误指他单（≠会话任务单）与 `detail` 成因（是否 `idempotency_in_flight`），**不以 `#N` 的出现频次/首个命中位置作判据**。

  **主语判据（单源）**：正文首句显式点名当前任务 `Issue #{current}`（有 PR 时再点名 `PR #{n}`）；他单编号写裸 `#N（仅作上下文引用）`，**不得占句首 / 主语位**。
  **触发条件**：仅当正文的**唯一主语单号**与当前任务单不一致（跨单真冲突）时才判 409；`body` 中 `#N` 出现次数、首个 `#N` 命中位置**均不作判据**（禁用按 `#N` 频次判定）。
  **合规示例**：`[Issue Agent] Issue #13415 的 Spec 已发布（关联 #2175）` → 放行。
  **违规示例**：`#2175 的三 runbook 补一致性断言` → 主语为 #2175，落当前单必 409。
- ⚠️ **405 降级（必须执行，不得丢弃审查结论）**：`pulls comments create` 返回 405 Method Not Allowed 时，属 **GitCode v5 API 端点方法级拒绝（open/merged PR 均可触发，与 PR 是否合并无关）**，不要归因为"PR 已合并"而放弃发评论——立即降级：
  ```bash
  grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" \
    --json '{"body":"[$AGENT_NAME] PR #'"$PR_NUMBER"' 审查报告（PR 评论端点 405，降级发至关联 Issue）\n\n{审查报告正文}"}' --json-out
  ```
  - body 注明 PR 编号与降级原因；评论前缀 `[$AGENT_NAME]` 规则不变。
  - **降级评论复用同一复核口径**：成功判据同为 `create --json-out` 返回的**非空 `id`**（记录该 `id`）；`git-repo issues comments list` 在 0.3.3 及以下为固定窗口（约 20 条），0.3.4 起支持 `--page`/`--per_page`——先 `--help` 探测，支持则分页读回，不支持则**不得**以窗口内读回作发布唯一判据、**不得**在参数不存在时重试；需旁证时取 `grape git-repo issues get` 出参的 `comments` 计数（同上方 ② ③）。
  - PR 无关联 Issue（`$ISSUE_NUMBER` 无法确定）→ 审查结论完整写入 Step 7 `tasks complete` 的 `result_text`/`conclusion`（不丢结论），并在 `actions` 标注「PR 评论 405 降级」。
- **「变更增量核对（复评）」条目（审查报告/证据模板必含，不得留空）**：body 必须有该节，三行齐全——
  - 增量 commit：`{OLD_HEAD}→{NEW_HEAD}`，commit N 个：`{sha1} {message1}`；`{sha2} {message2}`（数据来自 Step A2 ①）；
  - 涉及文件 + hunk 行号：`{file1} +a -b（hunk {file1:line}）`；`{file2} ...`（数据来自 Step A2 ②）；
  - 取证方式：`git show`（主路径）/ `contents --ref` 双拉（兜底，写明命中的触发条件）。
  - 首审（无前序 head）写「首审（无前序 head），按 PR 全量 diff 审查」；**不得**写「未核对」或留空（口径同 SKILL「输出规范」「输出自检」）。
- ⚠️ **L0 锚点新鲜度（先判再读）**：锚点已被覆盖（`STALE`）→ **禁止按旧锚点复量**、**禁止判「未回执」**；只允许重锚到窗口内最新回执或 `issues events` 回溯 + 标 `[degraded:comment-window]` + 写明定位窗口；四态判据 `FRESH` / `STALE` / `FULL` / `UNKNOWN`（映射 `HIT` / `OUT_OF_WINDOW` / `UNOBSERVED`，三态名出处 #1736）与照抄命令见 `references/grape-cli-capability-boundary.md`「L0 锚点新鲜度判定」；回执登记行必写本次寻址口径（`--number` 编号 vs `--issue_id` 内部 id）。
- **发评论前必做「输出自检」**（模板/契约/占位符核对，见 SKILL「输出自检」），自检不通过禁止发送（重试一次，仍失败输出显式错误说明）。
- **发评论后必做「任务态复核」**（只读，Step 6b 置点的前置）：
  ```bash
  # 评论事件可能把 pending_review 打回 active；用任务态读数确认当前值
  grape issues status get --issue_id "$ISSUE_ID" --json-out   # 看顶层 status
  ```
  - `status=active` → 评论已把点打回（正常）→ 继续 Step 6b 重新置 `pending-review`；
  - `status=pending_review` → 点仍在（无评论事件或平台未改）→ Step 6b 幂等重置无害；
  - `status` 为 `done`/`cancelled` 等终态 → 不重复置点，直接进入 Step 7 收尾。

### Step 6b · 审核点（pending_review）：审查通过分支**必做**（除非已合入/无需拍板）
> ⚠️ **审查通过 = 交付决策点**。凡是审查通过且 PR **未合入**、需用户确认是否合入的，**必须用 `pending-review` 显式置审核点**（飞书触达用户拍板）；**禁止在评论里只写"可合入/建议维护者确认"就直接收尾**——无审核点则用户无触达、状态不一致。
> 例外（可不置 pending-review）：PR 已合入、或纯上报无需用户拍板（如配置检查跳过）。需用户补充信息才走 `awaiting-input`（非拍板）。
> ⚠️ **顺序：置点必须排在 Step 6/6c 全部评论之后，并回指 Step 6「发评论后必做『任务态复核』」**——发评论会把 Issue 打回 `active`，所以**每轮都必须先发完全部评论（Step 6/6c）、按 Step 6 复核 `status`、再置 `pending-review`**；不要因「上一次已置点」跳过本步（上一次的点已被本轮评论打回 `active`）。置点后按下方「置点后复核」确认回到 `pending_review`。

```bash
# ⚠️ 下面三条（pending-review / review-pass / review-reject）仅收 --issue_id，不接受 --owner/--repo（口径表见 references/grape-cli-capability-boundary.md「issues 子命令参数口径（三套）」）
# ① 置审核点（review_points=审查结论，references=PR#；changed:true=成功）
grape issues pending-review --issue_id "$ISSUE_ID" \
  --json '{"review_points":"PR #'"$PR_NUMBER"' 审查通过（{结论摘要}），请确认是否合入","references":"PR #'"$PR_NUMBER"'"}' --json-out
# ② 回读核验（只读，置点后必做；不得用「重复 pending-review 看 changed」替代回读）
grape issues status get --issue_id "$ISSUE_ID" --json-out
# 期望 200：{"id":19008,"status":"pending_review","repo_key":"...","issue_number":4410,...}
```
- **参数面边界（与其余 issues 子命令不同）**：本命令**仅接受 `--issue_id`（+可选 `--json-out`）**，**不接受** `--owner` / `--repo`（issue_id 全局唯一，无仓库参数）。混传即报 `Error: No such option '--owner'`——属**参数错误**，不是权限不足也不是网络问题，**不要**改试 `--repo` / `--number`，也不要转 curl。
- **`$ISSUE_ID` 来源**：Step A1 已解析（优先 `$GRAPE_ISSUE_ID`；未注入时 `grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("issue_id",""))'`）。它是**需求卡片内部 id**（如 19008），**不是** `$ISSUE_NUMBER`（如 4410）；两者混用直接 404。
- **命令存在性判定（防空判，硬约束）**：凡得出「无该读命令 / No such command」结论前，**必须先 `grape refresh`**，再以 `grape commands issues`（应出现 `issues status get`，接口 `GET /api/issues/{issue_id}/status`）或契约快照 `tools/contract/grape_cli_contract.json` 的 `commands` 键为准；确需 live 参数/字段细节才 `timeout 20 grape issues status get --help`，`rc=124` 或空输出立即降级、不重试（见「命令发现降级」）。契约缓存过期造成的缺席**不得**作为命令不存在的证据，**不得**据此改走「重复 `pending-review` 反推 changed」。
- **回读字段口径**：实测 grape 0.3.4 / 契约 v2.3.0a1 返回 `id / status / repo_key / issue_number / title / completed_reason / completed_at`——**含 `status`，不含 `task_status`**。需要 `task_status` / `review_status` 时取 `grape issues detail`，不因该接口缺字段误判为调用失败。
- **短路分支（先于下方「用户评论续接」三分支判定）：`IS_AGENT_AUTHOR=1`（Agent 作者）且 `MANUAL_DIRECTIVE=0`（无人工指令）→ 只读状态核对，不重走审查链**（Step A0 判定表第 3 行命中时必走）：
  ```bash
  grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out   # ① task_status（=pending_review 即审核点仍在，只读）+ stage
  grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out    # ② head.sha / state / merged
  ```
  - **只读四不**：不发新审查报告、不发 `pulls comments create` 报告、**不重复置 `pending_review`（跳过下方①）**、不发起 A2A；同时**不刷新** `.last_pr_review/${PR_NUMBER}.sha`（head 未变，标记保持上一轮值）；读回仍 `pending_review` → 至多发一条幂等提示后直接 Step 7 收尾；PR 已 merged → 若 sre 尚无交办记录则补一次 `grape a2a handoff`（`agent=sre`，payload 同下方「用户同意合入」），再 Step 7（无待拍板）；审核点已丢失（`task_status` 非 `pending_review`）才允许补置**一次**（`issues pending-review --issue_id "$ISSUE_ID"`，`changed:false` 视为已存在、不重发提示）。
  - **幂等提示至多 1 条、正文带头部标记 `[qa-awaiting-human] PR #N`（可与 Spec/反馈里仅提及标记名的评论区分）**：发前先查重（`grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | grep -c "\[qa-awaiting-human\] PR #$PR_NUMBER"`），命中即 **0 追加**；未命中才发一条、显式写明等待人工确认合入/驳回：
    ```bash
    grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" \
      --json "{\"body\":\"[$AGENT_NAME] [qa-awaiting-human] PR #$PR_NUMBER 审查结论已给出，等待人工确认合入/驳回；本轮仅做只读状态核对，不重复复核、不再置审核点。\"}" --json-out
    ```
- **用户评论续接**（平台恢复 processing 后，下一轮 qa 事件按用户回复判定）：
  - 用户同意合入/完成 → `review-pass target=done` **并处理 PR 合入 + A2A 通知 sre**（仅最终合入决策；⚠️ **合入成功后必须 A2A 交办 sre，否则 SRE Agent 收不到后续部署/发布任务**）：
    ```bash
    # ① 标记审核通过（仅 pending_review 态有效）
    grape issues review-pass --issue_id "$ISSUE_ID" --json '{"target":"done","evidence":"用户确认合入（评论 {id}）"}' --json-out
    # ② 合入 PR（走 grape git-repo 合入流程；合并后在 Issue/PR 评论告知）
    grape git-repo pulls merge --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
    # ③ 合入成功 → 先登记 QA 结论（grape issues qa-conclusion --issue_id "$ISSUE_ID" --json '{"verdict":"pass","pr_number":0,"reason":"PR 审查通过并已合入"}' --json-out，否则 handoff 报 qa_verdict_inconclusive）再 A2A 通知 sre agent（否则 SRE 收不到后续部署/发布任务）
    grape a2a handoff --json '{"agent":"sre","payload":{"repository":"'"$REPO_FULL_NAME"'","account":"'"$ACCOUNT"'","issue_number":"'"$ISSUE_NUMBER"'","pr_number":"${PR_NUMBER:-0}","context":"PR #'"${PR_NUMBER:-0}"' 审查通过，用户确认合入且 PR 已合入。请执行部署/发布流程。"}}' --json-out
    ```
    - 若 `pulls merge` 失败（如 409 不可合并/冲突）→ 评论说明不可合入原因，不强行合并，**不 A2A sre**。
  - 用户同意继续下一环节（非最终合入）→ `review-pass target=processing`：
    ```bash
    grape issues review-pass --issue_id "$ISSUE_ID" --json '{"target":"processing","evidence":"用户确认（评论 {id}）"}' --json-out
    ```
  - 用户要求修改/打回 → `review-reject`（打回重做或转澄清）：
    ```bash
    grape issues review-reject --issue_id "$ISSUE_ID" --json '{"target":"processing","reason":"用户要求修改：{要点}"}' --json-out
    ```
- ⚠️ `pending-review` 不终态化（与任务周期正交）——**本轮仍走 Step 7 `tasks complete` 收尾**；`review-pass target=done` 才置 completed，**且需显式执行 `grape git-repo pulls merge` 合入 PR + A2A 通知 sre agent**（合入成功 + A2A sre 才算最终交付闭环）。
- ⚠️ 用户 `confirm-done`/`cancel` 是最高权威，Agent 判定不覆盖；`review-pass`/`review-reject` 仅在 `pending_review` 态有效（幂等，`changed:false` 则已终态/已退出，忽略）。
- 需用户补充信息（非拍板）→ 用 `awaiting-input`（见 vod-runbook 澄清流程），不混用。

### Step 6c · Agent feedback 审视（必做，紧邻收尾前；提交可选）
> 环节必做：**tasks complete 之前**审视一次是否遇 CLI/技能体验问题、有无明确可执行建议；**仅在有明确建议时**调用下方命令上报（无建议不调用）。审视结论写入 Step 7 `actions`，便于归档可见。

```bash
# ⚠️ 有明确建议时：以 --json 请求体传 Body fields：category（必填）、title（必填）、description（必填）、feedback_kind（可选）；
#   它们是 Body fields 不是命令行旗标——不存在 --category/--title/--description/--feedback_kind 独立旗标（传独立旗标报 No such option）；字段集以契约快照 `tools/contract/grape_cli_contract.json` 的 `commands["feedback submit"].body_fields` 为准；确需 live 字段细节才 `timeout 20 grape feedback submit --help`，`rc=124` 或空输出立即降级、不重试（见「命令发现降级」）；
#   title 以 `[Agent feedback]` 开头（便于转 Issue 后辨识来源）；仓库/任务/技能/event_seq 由服务端从本次会话的 GRAPE_SESSION_TOKEN 自动归属（Agent 无需、也不应传）；
#   每任务 ≤2 条，429 即停不重试；`grape commands feedback` 未见命令 → 不启用，不 curl 兜底；body 不含 token/密钥/内部路径
grape feedback submit --json '{
  "category": "suggestion",
  "feedback_kind": "skill_quality",
  "title": "[Agent feedback] grape 命令与文档不符：关于 --xxx",
  "description": "source_agent=qa; skill=qa-cli; skill_version={当前技能版本|unknown}; env={GRAPE_SERVER_URL|unknown}; cli={grape --version|unknown}; os={os|unknown}; repo={owner/repo|unknown}; evidence={file:line}; repro={steps}; expected={...}; actual={...}"
}' --json-out
# 溯源模板（单源）：env=$GRAPE_SERVER_URL；skill_version=当前技能 SKILL.md 的 version；cli=grape --version；os=uname -srm
# 契约 body 无这些字段 → 写入 description 文本；缺值写 unknown；不写 contract/snapshot_sha/branch/commit/package
```
- **本命令只有四个选项**：`--json` / `--json-file` / `--json-out` / `--dry-run`。`--category` / `--feedback_kind` / `--title` / `--description` 等**逐字段选项契约里不存在**，照抄旧写法会 rc=2 报 `No such option '--category'`；`category*` / `title*` / `description*` 是 **body 必填字段**，只能经 `--json` 请求体传入（`feedback_kind` 为可选 body 字段）。
- **照抄自检（`--dry-run`，零副作用）**：提交前把样例行末的 `--json-out` 换成 `--dry-run --json-out` 预览，应 rc=0、`body` 非空且字段均属允许集（`category` / `title` / `description` / `feedback_kind` / `attachment_name` / `attachment_url` / `page_url` / `repo_key` / `event_seq`）；预览出现 `body: (none)` 即未带 `--json`，按 Step 7 的 422 口径补齐。
- **审视触发**（有则上报，无则跳过）：命令/参数报错与文档不符、命令缺失、依赖 --help 反复试错、token/步骤浪费、审查/工作流流程指引与实际 CLI 行为偏差。
- **提交失败静默**：feedback 是附带动作，失败不影响后续收尾（已在 tasks complete 前，直接继续 Step 7）。

### Step 7 · 任务完成流程（必做，任何分支都必须执行到最后）
> ⚠️ **强约束：本技能收尾 = 调 `grape tasks complete`（情形一）**。任何分支最后一步都必须调用，**评论发完 ≠ 任务完成**；只调 complete，不再输出 JSON 块。
> ⚠️ **必须带 `--json` 请求体**：`tasks complete` / `feedback submit` 均为请求体必填端点，裸命令（无 `--json`）→ 平台返回 **HTTP 422 `body Field required`**（`--dry-run` 可见 `body: (none)`）；422 属「命令写法不全」，不是 token/权限问题。

```bash
# 收尾顺序：先 tasks complete 落任务态，再回读；回读拆两段，不得在 complete 之前期望 done
grape tasks complete --json '{
  "result_text": "结论：PR #'"$PR_NUMBER"' 审查完成（配置检查通过 / 发现 X 项问题）。回执落点：{issue_comment 触发轮写 location=issue#$ISSUE_NUMBER comment_id={comment_id}；其它轮写 location=pr#$PR_NUMBER comment_id={comment_id}；折叠轮写 location=none}。折叠轮追加：folded={bool} reason={reason} incoming_comment_id={id} key={sha8} chain_epoch={n} receipts={n} terminus={bool}",
  "next_step": "done",
  "verdict": "{pass|pass_with_mustfix|fail|blocked|infra_error|policy_blocked}",
  "actions": ["代码审查 + 工作流审查", "发布问题评论 + 汇总评论", "A2A 交办 coding Agent 修复", "A0b 折叠：{reason}（非折叠轮写「无」）", "Agent feedback 审视：{无建议 / 已提交 #xxx}"],
  "conclusion": "PR #'"$PR_NUMBER"' 审查结论：{通过 / 需修改}；发现问题 {n} 项；A2A 交办 coding",
  "artifacts": ["审查报告回执（location={issue|pr}#{N}，comment id=XXXXXX）", "A2A event seq=XXXX / 轻量交棒 next_hop.seq=XXXX"],
  "issue_summary": "PR #'"$PR_NUMBER"' 审查完成 | 结论 {通过/需修改} | 发现 {n} 项 | A2A {已/未}交办"
}'
```
> **回执落点口径（与 Step 6 同源）**：`issue_comment` 触发轮（判据 A 命中）写 `location=issue#$ISSUE_NUMBER`、回执命令为 `grape git-repo issues comments create`；PR 触发轮写 `location=pr#$PR_NUMBER`；折叠轮写 `location=none`。`artifacts` 的 comment id 取 `create --json-out` 返回的非空 `id`（不取 list 序号/本地计数），与 Step 6 成功判据一致。`verdict` 按审查结论传 `pass` / `pass_with_mustfix` / `fail` / `blocked` / `infra_error` / `policy_blocked`；`next_hop` **只在需修改分支且 Step 5 路径 A 被 `qa_verdict_inconclusive` 拦截时**传 `coding`（其它分支不传该字段），回执返回 `next_hop.seq`（取不到用 `a2a status` 回读 `events[].seq` 核验）并记入 `artifacts`，同轮不得再补发 `a2a handoff`；完整路径 B 模板见 `references/qa-verdict-handoff.md`。

```bash
# 回读 ① 任务态（complete 之后）：status=done/已完成；不一致 → 记 unobserved，不宣称完成
grape issues status get --issue_id "$ISSUE_ID" --json-out
# 回读 ② PR 合并态：按分支给期望——已合入 state=merged；未合入 open-待拍板；不一致才记 unobserved 并说明
grape git-repo pulls get --owner "${REPO_FULL_NAME%/*}" --repo "${REPO_FULL_NAME#*/}" --number "$PR_NUMBER" --json-out
# 期望：merged / open-待拍板；不得恒记 unmerged，也不得在 complete 前用 status=done 判等
```
> `next_step` 值域：空串 / `done` / `reply_comment` / `cross_scene_handoff` / `a2a_need_clarify` / `wait_for_dispatch` / `a2a_{agent}`（如 `a2a_coding`）；不得写执行状态。`verdict` 值域：`pass` / `pass_with_mustfix` / `blocked` / `fail` / `infra_error` / `policy_blocked`；`blocked`/`fail`（未传 `next_hop`）落阻塞态并阻断自动进入 `pending_review`，需同时写 `blocked_reason` 与 `resume_entry`。`already:true` 忽略。折叠轮（`folded=true`）`next_step=done`，不再交办、不再等待回复。路径 B 轻量交棒（`next_hop=coding`）`next_step=a2a_coding`，以回执 `next_hop.seq` 为交办证据。**然后结束任务**
