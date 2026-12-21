# Coding 云沙箱取码 Runbook（Issue #5452）

> 适用范围：云沙箱（CubeSandbox 等）编码任务。目标：`/home/user/repo` 始终满足 <!-- secrets-check: allow (沙箱箱内路径，与 asset_paths.py 部署契约一致，非服务器内部路径) -->
> "可直接 clone"语义，平台资产与代码检出目录彻底解耦。

## 目录契约（单一事实源）
| 路径 | 语义 |
|------|------|
| `/home/user/repo` | 代码检出目录（cwd / `GRAPE_TASK_CWD`）；为空目录或已克隆 `.git` 工作树 | <!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) --> |
| `/home/user/.grape-assets/skills` | 平台技能物化目录（`{{SKILL_DIR}}`） | <!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) --> |
| `/home/user/.grape-assets/project-info` | 项目知识目录（`{{PROJECT_INFO_DIR}}`） | <!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) --> |
| `/home/user/.grape-assets/knowledge` | 沉淀知识目录（`{{KNOWLEDGE_DIR}}`） | <!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) --> |

## 标准取码流程（未克隆时）
```bash
cd "$GRAPE_TASK_CWD"        # = /home/user/repo <!-- secrets-check: allow (沙箱箱内路径，非服务器内部路径) -->
git clone "$REPO_URL" .     # 一次成功，无需 mv/rm 任何平台目录
```
- 目录里**不应**出现 `.project-info`/`.skills`/`.knowledge`；若出现说明平台资产
  未迁出，应报告平台缺陷，而不是手工搬移。
- 已克隆时复用工作树，不要再次 clone 到子目录。

## 幂等 repo ensure（平台内部）
- `CubeSandboxInstance.ensure_repo()`：
  - 已克隆：复用并按需切到工作分支；
  - 未克隆：迁移遗留平台资产、保证空目录可直接 clone；
  - `clone=True`：具备 repo 信息时主动克隆。
- 重复调用幂等，不得重复建目录或重复克隆。

## 禁止事项
- ❌ agent 自行 `mv`/`rm` 平台资产（`.skills`/`.project-info`/`.knowledge`）为 clone 腾路。
- ❌ 把平台资产写回 repo 根（会重新制造"非空无 `.git`"）。
- ❌ 在 repo 内创建平台资产目录绕过硬编码路径。

## 可观测
日志检索 `bootstrap_ms=` 可获得"建箱 → repo/资产就绪"耗时；同时记录
`bootstrap_repo_state`（`empty`/`cloned`）、`bootstrap_repo_dir`、`bootstrap_asset_root`。
