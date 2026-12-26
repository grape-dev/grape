# Plan — Issue #7035

## 落点

| 文件 | 改动 |
|---|---|
| `src/domains/runtime/agents/materializer/skill_dir_guard.py` | 新增：目标裁决 + 物化后自检 + 沙箱 probe 适配 |
| `agents/materializer/skill.py` | `_skill_target_dir` 取裁决结果并缓存；物化成功后自检 |
| `agents/materializer/sink_cloud.py` | `skill_dir` 保持纯读取（裁决由 `SkillMaterializer._skill_target_dir` 完成）；暴露 `git_probe` 供沙箱内 git 探测 |
| `engine/worktree_guard.py` | `WORKSPACE_EXCLUDE_PATTERNS` 收紧 `.grape/skills` 白名单 |
| `engine/agent.py`、`pipeline/event_pipeline.py` | 本机 worker / 直连物化入口共用裁决与占位符 |
| `.gitignore` | 不修改：复用既有 `.grape/skills` 白名单口径，本 PR 不改该文件 |
| `tests/runtime/agents/test_issue_7035_skill_dir_guard.py` | 裁决三分支 + 自检 + rebase 端到端 |

## 关键设计

- **判定依据**：`git ls-files -- <目标>` 判是否含已跟踪文件；`git check-ignore -q -- <目标>`
  判是否被忽略。两者任一为「会被跟踪」即改道。`check-ignore` 对尚不存在的目标同样有效，
  因此判定发生在落盘之前。
- **探测通道注入**：`probe(worktree, args)` 抽象 git 查询——本机复用 `repogit._run_git`，
  云沙箱用 `sandbox.run_cmd`，四种执行入口共用同一份裁决逻辑。
- **exclude 登记**：复用 `repogit._exclude_in_git`（内部走 `worktree_guard.append_exclude_patterns`），
  不新增第二份 `info/exclude` 写入实现。远端通道无等价能力时传 `register=None`，由仓库
  `.gitignore` 与自检兜底。
- **自检**：`git status --porcelain -z --untracked-files=all -- <目录>`；非空时只删除
  本次写入清单（`written`）内且状态为 `??` 的条目，其余未跟踪条目记入 `dirty` 保留，
  已跟踪改动保留并记 WARNING。远端 probe 不执行本地删除；探针返回非零/异常或远端不可见
  时按未检查返回（`clean=False, checked=False, skipped=原因`），不阻断物化。
- **占位符同源**：裁决结果缓存在物化器实例上，一次任务一次探测，写入端与
  `{{SKILL_DIR}}` 替换端必然同值。

## 风险

| 风险 | 处置 |
|---|---|
| 改道后引擎读不到技能 | `{{SKILL_DIR}}` 统一取裁决结果，四个入口同源 |
| `info/exclude` 出现第二处写入实现 | 只用 `repogit._exclude_in_git` |
| 清理误删用户文件 | 只删本次写入清单内、git 判为未跟踪的条目；清单外未跟踪条目与已跟踪改动不碰 |
| 远端沙箱路径本机不可见 | 探测失败即跳过自检/裁决，行为与改动前一致 |
