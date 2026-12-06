# Spec — Issue #6101：场景实现仓声明 + coding 派发前目标仓校验

> 完整 Spec 见 Issue #6101 评论（id=207287771，issue agent 发布）。
> 目标分支：`weekly-mys`。

## Objective
场景的 Issue 宿主仓库与代码实现仓库分离时，coding 派发前即可获得明确的实现仓落点，
避免在错误仓库空跑、零 PR、回退人工。

## Scope (In)
1. 场景高级选项（`advanced_options`）支持声明目标实现仓库：`target_repo`（字符串或
   `{repo_key, branch}` 对象）+ `target_branch`；可回退取 `linked_repos` 中标注
   `role=target|implementation` 的仓库；都没有则回退宿主仓（向后兼容）。
2. coding 派发时注入目标实现仓与基础分支环境变量（`GRAPE_TARGET_REPO` /
   `GRAPE_TARGET_REPO_BRANCH`），并把目标仓并入 `GRAPE_LINKED_REPOS` 以便复用既有
   linked-repo worktree 初始化链路。
3. coding A2A 派发前校验目标仓库具备 Spec 声明的 Affected Modules / 语言栈：
   - Spec 声明来源：场景高级选项 `required_languages` / `required_modules` +
     Issue 最新 Spec 文本中的路径/语言声明；
   - 不匹配 → 阻断派发（fail-closed，`handoff_result=rejected` + 可操作提示），并
     支持配置 `mismatch_action=fallback_issue` 回退 issue 阶段补配置。
4. 无目标实现仓（宿主仓即实现仓）时行为完全保持现状（向后兼容）。

## 设计扩展（非权威 Spec 强制，合理增强，此处明示）
- 场景高级选项 `required_languages` / `required_modules` / `mismatch_action` 为显式校验配置；
  未配置时从 Spec 文本 best-effort 提取。
- `GRAPE_TARGET_REPO` / `GRAPE_TARGET_REPO_BRANCH` / `GRAPE_TARGET_REPO_FULL_NAME` 为派发注入 env。
- 「读取 Issue 最新含 Affected Modules 的评论作为 Spec 文本」为 best-effort 读取。

## Out of Scope
- 跨仓 push 权限体系本身（#4996）。
- 仓库选择面 UI 拓展（#5083）。

## Acceptance Criteria
- [x] 场景配置可声明与 Issue 宿主仓不同的实现仓库，coding 派发上下文正确注入该仓库与基础分支。
- [x] coding 派发前执行 Spec 模块/语言栈存在性校验，不匹配时阻断或回退并给出明确提示。
- [x] 复现场景（Issue 在反馈仓、实现模块在前端仓）下 coding 可在实现仓产出可验证 PR：目标仓并入 `GRAPE_LINKED_REPOS` 并由既有 linked-repo 链路初始化 worktree，coding prompt 显式声明目标仓为实现落点（`GRAPE_TARGET_REPO*`）。
- [x] 自动化测试覆盖：配置注入、校验阻断/回退、成功派发路径。
- [x] 所有现有测试通过。