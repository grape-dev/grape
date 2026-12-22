# project-info degraded 降级取证路径（Issue #3439）

> 适用：VOD / Issue / Coding 等下游 Agent 读取项目知识基线时遇到 `meta.degraded=true` 或文档空节。
> 官方技能 runbook（issue-cli / vod-cli / coding-cli 的基线降级小节）应包含本页同款段落（skills 由独立 grape-skills 仓库供给，`scripts/sync_skills.sh` 铺入；本页为权威文本）。

## 1. 先读降级原因（不要把降级误判为"仓库为空"）

`grape repos project info --owner <owner> --repo <repo> --json-out` 的 `meta`：

- `degraded`（布尔，兼容保留）+ `note`（英文摘要）。
- `degraded_reason`：机器可读原因码（Issue #2140 契约，单值；`degraded=false` 为空串）。枚举：
  - `no_source` — 仓库为空（无分支/无提交），属正常可预期状态。
  - `worktree_prepare_failed` — 分析副本准备失败（克隆/检出/权限/网络）。
  - `codegraph_unavailable` — codegraph 二进制缺失或仓库未建索引。
  - `analysis_error` — 分析过程自身异常。
  - `unknown` — 无法归类（含构建锁丢失）。
- `degraded_reasons`：`[{code, stage, message}]`，与 `degraded_reason` 同枚举表，补充阶段与人类可读说明；`degraded=false` 时可能含 `branches_analyzed_empty`（分支列表探测失败、`branches_analyzed` 回落 main/master 推断）。
- `degraded_reason_text`：人类可读摘要（多条以 `；` 连接）。

产出文档（project-graph.md / project-capabilities.md）空节语义：

- 「本节未生成：<原因>」= 生成失败降级，**不代表仓库无该能力**。
- 「N/A（无对应内容）」= 非降级真空（分析完成、确实无对应内容）。

## 2. 兜底取证路径（目标分支确定 → tree → contents）

```bash
# ① 目标分支：$GRAPE_WORK_BRANCH（权威）→ 仓库默认分支 → main/master 探测
TARGET_BRANCH="${GRAPE_WORK_BRANCH:-$(grape git-repo repo --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out | jq -r '.default_branch // "main"')}"
# ② 目录结构兜底
grape git-repo tree --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$TARGET_BRANCH" --depth single --json-out
# ③ 关键文件原文兜底（README 优先，按需逐文件）
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path README.md --ref "$TARGET_BRANCH" --raw
# 若 main 404 → --ref master 重试
```

## 3. 结论标注

相关结论标注 `[degraded]`，并注明 reason code（如 `[degraded: codegraph_unavailable]`），便于下游区分「基线不可信」与「仓库确实无内容」。