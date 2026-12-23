# open-source-compliance-review

对外开源前的 **PR 双轨审查**：①开源合规（凭据/内部资产/commit 规范/收尾质量）②代码坏味道（Fowler 22 种 + 7 类工程反模式）。
只读审查、只发一条 PR 评论，不修代码、不合并 PR、不发起交办。

## 适用

- 仓库准备对外开源，需要对每个 PR 留一条可追溯的合规审查记录；
- 或只想在任意仓的 PR 上加一把「合规 + 坏味道」的轻尺（单节点，无上下游依赖）。

## 前置

| 项 | 要求 |
|---|---|
| grape CLI | ≥ 0.3.4（`grape --version`；0.3.4 起才解析 `$GRAPE_AUTH_FILE` 文件通道），未装：`python -m pip install git+https://gitcode.com/grape-dev/grape-cli.git`（平台公开安装源） |
| 凭据 | 由平台注入，无需手动 export：`$GRAPE_SESSION_TOKEN`（或 worker 模式 `$GRAPE_AUTH_FILE`）；`$GRAPE_AUTH_READY=1` 为就绪位 |
| 仓库 | 需已被 Grape 托管并完成 webhook 配置（PR 订阅才能触发） |
| 版本控制平台 | GitCode / GitHub（`grape git-repo` 统一接口；GitLab 结构支持但未实测） |
| 安装凭据（仅装场景时） | `scenes check name` / `scenes create` / `scenes advanced options set` 属 user_only：需账号/Web JWT 通道（`GRAPE_API_TOKEN` 或 `GRAPE_CLI_MODE=USER`），worker 会话 token 会 403 |

## 安装（单仓）

```bash
# 1) 打包（在技能目录的上一级执行；顶层目录必须等于技能名）
#    包含 SKILL.md / references/ / scripts/ / README.md / LICENSE
zip -qr open-source-compliance-review.zip open-source-compliance-review

# 2) 上传到目标仓（repo scope）
grape --timeout 90 skills upload --scope repo --repo {owner}/{repo} --agent_type qa \
  --file open-source-compliance-review.zip --category_id 0 --json-out

# 3) 建场景（节点只有一个 qa → 双轨审查；handoff=complete）
grape scenes check name --name "代码合规检查" --scope repo --repo {owner}/{repo}
# 用上一步返回的 skill_id 填 nodes[0].skill_id 后 create
```

也可用 `scripts/install_repo.sh --owner O --repo R --skill-id {skill_id} --dry-run` 先看命令序列再执行。

## 判据与「默认值」

- 合规判据：`references/compliance-checklist.md`（§0–§3、§7）
- 坏味道判据：`references/code-smells-checklist.md`（§CS1–§CS8）
- §0 的三条策略（新建公开仓 / 原地重写 / 仅一个开源分支）与 §1.4 删除路径、§2 提交英文化均为**默认值**，可按自身开源策略修改；改判据后需自行回归（说明见 `compliance-checklist.md` §0「默认值与修改影响」）。本技能不提供运行期开关。

## 输出

一条 PR 评论（`[QA Agent]` 前缀）：
- 总体结论（两轨并列、互不推导）：开源合规（通过/不通过 + 计数）+ 坏味道审查（发现计数与分级）
- 本轮增量（base..head 文件数/commit 数）
- 逐项明细（章节·检查项·结论·证据定位）
- 代码坏味道报告（独立区块，按 Critical/Required/Suggestion 分级）
- 遗留项跟踪（存量问题只更新状态，不影响结论）
- 整改建议

## 目录

```
SKILL.md
references/compliance-checklist.md     # 开源合规 29 条三态清单（§0–§3、§7）
references/code-smells-checklist.md    # 八大类坏味道
references/review-runbook.md           # 执行走查表 Step 0–5
references/grape-cli-reference.md      # 命令子集与能力边界
scripts/install_repo.sh                # 单仓安装脚本（支持 --dry-run）
```

## 边界

不做功能/逻辑正确性判定；不做修复；不合并 PR；不改写 Issue 正文；不发起跨场景交办。

## 许可

Apache-2.0，见 `LICENSE`。本技能包独立采用 Apache-2.0，与仓库根 `LICENSE`（MIT）并存；对外分发以子包 `LICENSE` 为准。
