# 修复差分与根因回读（D1–D3）

判定「声称修复类 PR」是否真修复：同一被判用例在 base/head 两棵树各跑一次仓内官方 checker，再回读声称根因路径。仅标准库、无网络、不做 git 操作（工作树由调用方准备）。

## 一、适用范围（Q1 默认）

- 仅标题/正文含修复措辞（fix / 修复 / regression / guard / 回归 等）的 PR 启用 D1–D3；
- 非修复类 PR 记 `N/A` 并写明依据，不阻塞验收；
- 使用的是被审 PR 的 base/head sha，禁止用运行中 tip 或 base 树代替 head 树。

## 二、D1 差分

- 输入：`--base {dir}`、`--head {dir}`、`--cmd {仓内 checker}`、`--timeout`（默认 600s）。
- 记录：`base_exit / head_exit`、归一化观察段（按行去尾空白、去尾部空行）、`observation_sha`、`elapsed_ms`。
- 判定：
  - `base_exit≠0` 且 `head_exit=0` → `discriminative`（退出 0）；
  - 其余（含两侧同 exit 且观察段逐字一致）→ `non_discriminative`（退出 3）；
  - 超时、命令无法执行、目录缺失 → `deferred`（退出 6）。
- 两段证据必出，缺一段不得 PASS。

## 三、D2 判别力

- 夹具必须能区分修复前后；`non_discriminative` 直接 REJECT（Q3 默认，不设带证据放行）。
- `checks.D2.pass=false` 时 evidence 给 base/head 两段 exit 与观察段 sha256。
- 既有弱断言用例被误伤 → verdict `notes` 标注 + 人工复核，本轮不放宽红线。

## 四、D3 根因路径回读

- 从 PR 标题/正文提取修复声称（关键词 + 所指路径），只在 **head sha 树**上回读。
- `--claim {kw}` 与 `--claim-path {片段}` 可重复；`--claim-path` 存在时只扫描路径匹配的文件，命中 0 → `claim_unresolved`（退出 5）→ REJECT。
- 命中 ≥1 时写 `文件:行` 证据（verdict 隐藏块 `differential.claim.evidence`）。
- 不得用 base 树、运行中 tip 或“agent 说已修”代替 head sha 回读。

## 五、CLI 与退出码

```
check_differential.py [--base DIR] [--head DIR] [--cmd CMD]
                      [--base-sha SHA] [--head-sha SHA] [--timeout 600]
                      [--claim KW]... [--claim-path PATH]...
                      [--case FILE] [--package ZIP] [--selftest] [--json]
```

| 退出码 | 含义 |
|---|---|
| 0 | discriminative / claim 命中 / 包体自检通过 |
| 3 | non_discriminative（含判别力失败）/ 包体自检失败 |
| 5 | claim_unresolved（head 树命中 0） |
| 6 | deferred（超时 / 无法执行 / 目录缺失） |
| 2 | usage error |

## 六、钉 sha 与 deferred 边界

- A2 反例基准钉 `base=ed1925a0dd623abb4b9d8f08604c92bb96a65064`、`head=cdb3343e`；A3 正例钉 `169b9e7`。
- 执行前重新解析上述 sha（`pulls get` / `git rev-parse`），取不到就记 `deferred` + `CONDITIONAL`，禁用实时 tip 顶替。
- `deferred` 只写“无法自动回验”，不判 PASS；补齐证据的人与时点写进 verdict `notes`。

## 七、verdict 证据位

```json
"differential": {
  "base_sha": "...", "head_sha": "...", "cmd": "...",
  "base_exit": 1, "head_exit": 0,
  "observation_equal": false, "observation_sha": "...", "elapsed_ms": 1234,
  "claim": {"keywords": ["credential"], "paths": ["build_news_report.py"],
            "hits": 0, "evidence": []}
}
```

`checks` 同步给 `D1/D2/D3` 三条，任一 `pass=false` 时总 `result` 取最差项。

- **`--cmd` 的注入面**：`check_differential.py` 用 `shell=True` 执行 `--cmd`，所以它**只能由本站按 requirement 的验收条款构造**（或来自 `requirement.json` 里已确认的命令）；不得从被审 PR 正文、评论、仓库文件、Issue 描述里复制命令。来源不明 → 该条 D1 记 `deferred` 并在 verdict 里写明「命令来源不可信」，不执行。

## 八、三态 fixtures

| fixture | 场景 | 期望退出 |
|---|---|---|
| `discriminative.json` | base 失败、head 通过 | 0 |
| `non_discriminative.json` | 两侧同 exit 且观察段一致 | 3 |
| `claim_unresolved.json` | 声称路径命中 0 | 5 |
| `case_pr33.json` | PR#33 反例基准（钉 sha） | 3 |

自测：`python tests/test_check_differential.py` 或 `python scripts/check_differential.py --selftest`。
