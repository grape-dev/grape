# Issue #6174 Spec：workflow scope 能力位与推送前置判定（coding 任务 CI 门禁交付）

## 目标
coding 任务在需要新增/修改 `.github/workflows/*`（CI 门禁等）时能正常 push 闭环
Required 交付物；凭据 scope 不足时，在**凭据换发阶段**即返回结构化、可操作的指引
（`WORKFLOW_SCOPE_REQUIRED`，HTTP 424 语义），不再出现「远端裸拒绝 + Agent 反复试错」。
Success：声明需要 workflow 写的任务 100% 可推送；未声明/无权限任务拿到指向
「补何种权限、在哪补、可选的降级路径」的确定性回执。

## 现状（基线盘点，2026-12-08）
| 环节 | 已有实现 | 缺口 |
|------|---------|------|
| 绑定期探测 | `settings.py::_apply_github_scope_probe`（#3386）落 `<p>_pat.workflows_write` | 仅按 GitHub 名字分派 |
| 推送预检 | `branch_guard.check_workflow_scope_push` / `decide_workflow_scope_push`（#3386） | `provider != "github"` 字面量分派；未知态一律放行（advisory） |
| 推送链路能力位 | `repo_manager.push_workflows_capability`（#4301），凭据级/仓级/平台级三档 | `_WORKFLOWS_SCOPE_PLATFORMS = frozenset({"github"})` 平台名字面量列表 |
| Spec 阶段阻断 | `prompt_builder._build_workflows_blocker_section`（#4301） | 只落到 prompt 文案，无稳定 error_code |
| 稳定错误码 | `credential_errors.CredentialErrorCode`（#3427/#5980） | **缺 `WORKFLOW_SCOPE_REQUIRED`** |
| 凭据换发面 | `GET /api/repos/{owner}/{repo}/git-credential` | **不回执 workflow 能力状态、不 fail-fast** |
| 按需开关 | 无 | **`requires_workflow_write`（默认 false）未实现** |

原始失败现场：`pangpang20/sjzl_question`，`grape git push origin feat/issue-1-pr2-fix`，
提交含 `.github/workflows/ci.yml` → 远端 `refusing to allow a Personal Access Token to
create or update workflow without workflow scope`，Required 项无法闭环。

## 范围
### In
1. **门禁卡驱动**：「哪些平台的 workflow 文件写受凭据 scope 门禁」由平台卡
   `workflows_write`（D105-18 既有位：False=平台默认不具备）单一决定，
   删除 `provider != "github"` 与 `frozenset({"github"})` 两处平台名分派。
2. **能力真源单一**：保留 `push_workflows_capability` 三态链路（仓 bot → 平台 bot → PAT →
   登录渠道），并新增「按本次实际推送凭据档位」的轻量读取
   `workflows_capability_for_credential`，供换券端点在不重复解析令牌的前提下复用。
3. **错误契约**：`src/kernel/credential_errors.py` 新增 `WORKFLOW_SCOPE_REQUIRED`
   （424）+ 单一文案/结构化 detail 构造器 `workflow_scope_required_detail`。
4. **凭据换发面**：门禁平台的 `git-credential` 回执新增 `workflow_write`（三态）、
   `workflow_write_source`、`workflow_write_required`、`workflow_capability_key`；
   命中「任务已声明需要 workflow 写」且能力**不是 True** → 424 fail-fast。
   未门禁平台（卡 `workflows_write=True`）回执不新增字段（零回归）。
5. **按需开关**：仓库级 `requires_workflow_write`（rc 表 `cred_type`，默认 false）
   + 任务级换券头 `X-Grape-Requires-Workflow-Write: 1`（默认不声明）。
6. **推送预检**：`decide_workflow_scope_push` 增 `required` 入参——声明必需时未知态
   fail-closed 并回 `error_code=WORKFLOW_SCOPE_REQUIRED`；未声明时保持 #3386 的
   advisory 行为（未知不误判阻断）。

### Out of Scope（跨仓/跨域，本仓只出契约）
- grape-cli 仓 `grape git push` 的 stderr 识别实现（按本 Spec 契约配套，见下「CLI 契约」）。
- 场景卡/任务表新增 `requires_workflow_write` 列（需迁移；本棒用 rc 数据行 + 请求头，
  零 DDL）。
- 放宽任何仓库 CI 写能力、改分支保护、改远端平台策略。

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 门禁判定源 | 平台名字面量 / 平台卡 | 平台卡 `workflows_write` | 既有位已表达「平台是否默认具备 workflow 写」；零新增列、零迁移，符合「改卡不改分支」 |
| 新增卡字段 | 新建 `workflow_scope_guard` 列 | 不新增 | `configs/platforms/*.json` 未知键会整条拒绝平台（2026-11-20 事故），新字段必须有表列 → 引入 DDL；既有位语义已覆盖 |
| 未知态策略 | 一律 fail-closed / 按需 fail-closed | **按需** fail-closed | #4301 实测 89 个 gitcode/gitee 仓会因此误报；「显式声明必需」才阻断，其余保持 advisory |
| 阻断位置 | 仅 push 失败后 / 仅派发 | 换券 + 推送预检双保险 | 换券是 CLI 唯一必经入口；预检兜住服务端 guarded_push |
| 开关默认值 | 默认开 / 默认关 | **默认关** | 最小权限：不默认给所有仓库/任务加门禁 |
| CLI 归属 | 本仓实现 push 解析 / 契约在本仓 | 契约在本仓，CLI 独立实现 | CLI 独立发布，避免契约漂移 |

## CLI 契约（grape-cli 仓配套，本仓为真源）
- 触发：stderr（不区分大小写）含 `without workflow scope` 或
  `refusing to allow a Personal Access Token ... workflow`。
- 输出：`error_code=WORKFLOW_SCOPE_REQUIRED`、非零退出码、可操作指引（所需权限 → 在哪补 →
  降级路径）、保留原始 stderr 摘要；**不自动重试**。
- 换券命中：`GET /api/repos/{owner}/{repo}/git-credential` 返回 424 且
  `detail.error_code=WORKFLOW_SCOPE_REQUIRED`，CLI 原样透出、不重试。

## 接入类六项
1. **卡字段清单**：使用既有平台卡 `workflows_write`（bool，默认 True；github=False），
   无新增字段、无新增表列；能力语义与 D105-18 同源。
2. **注册表条目**：平台卡 `workflows_write` 即门禁位；凭据能力位键 `workflows_write`
   复用 rc 表 `cred_type`；新增开关 rc `cred_type=requires_workflow_write`。
3. **契约实现**：`platform_card.platform_gates_workflow_write`（卡读取）→
   `repo_manager.workflows_probe_supported`（门禁+探测器注册）→
   `branch_guard.decide_workflow_scope_push`（纯判定）→ `repos.get_repo_git_credential`
   （换券回执/阻断）。未注册平台/无卡 → 门禁 False（不误报阻断）。
4. **影响面**：白名单口径 =「仓库显式声明 `requires_workflow_write=true`」或
   「任务换券显式带头」；默认关闭 → 既有平台与未声明任务零行为变化；回滚 = 删除/置 false
   该 rc 行即恢复原行为，不迁移凭据、不回填数据。
5. **用例三件**：① 未注册平台/未声明 → 不阻断且显式不判具备（有对应用例）；
   ② PAT-only 全链路不触登录渠道探测（用例断言渠道探测未被调用）；
   ③ 正向：声明必需 + 能力 True → 放行且回执 `workflow_write=true`。
6. **收尾自报**：`grape tasks complete` 附 `standards`（families/checks/missing），
   以脚本结果为准。

## 验收标准
- [ ] 平台门禁由卡决定：github 走门禁、gitcode/gitee 不门禁；自定义/未注册平台不门禁且不误报。
- [ ] `WORKFLOW_SCOPE_REQUIRED` 存在于错误码枚举，文案含「所需权限 / 补齐方式 / 降级路径 / 不要重试」。
- [ ] 门禁平台的 `git-credential` 回执 `workflow_write` 三态 + 来源 + 是否必需；
      未门禁平台不新增字段（零回归，`not_gated` 仅内部态不回执）。
- [ ] 仓库声明必需且能力非 True → 换券 424 `WORKFLOW_SCOPE_REQUIRED`，不下发凭据。
- [ ] 未声明（默认）→ 换券行为与现状一致（零回归）。
- [ ] `decide_workflow_scope_push` 未声明时未知态仍 advisory；声明时未知态 fail-closed 并带 error_code。
- [ ] `requires_workflow_write` 默认 false，rc 行 `true` 生效，置空/`false` 恢复默认。
- [ ] 既有 #3386/#4301/S103/D105M 用例全绿；新增用例覆盖上述每条。