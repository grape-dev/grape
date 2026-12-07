# Issue #5307 — 会话级 `tk_` 对 Issue 元数据写与里程碑的权限契约

> 目标分支：`arch-weekly-11-yaw` | 状态：方案 B（维持 403 + 文档降级）

## 背景

后台反馈 #21826（skill_id=2755 issue-cli，official）：issue-cli 技能要求用
`grape git-repo issues update` 写 `labels`/`assignee`/`milestone_id`、用
`grape git-repo milestones create` 排里程碑，但会话级 `tk_` 对这些写操作返回
`403 会话 token 只能建 PR/评论`，与技能声明不一致，导致每轮按流程必然试错一次 403。

## 结论（方案 B）

平台侧维持 403（方案 A「放行受限字段」待平台安全 owner 裁决后再启用），但把权限边界
做成**可执行**的：

- 会话 token 写白名单**仅**：建 PR、建 Issue、PR/Issue 评论。
- 以下写操作 403：Issue 元数据 PATCH（`labels`/`assignee`/`milestone_id`）、里程碑
  创建/更新、merge/close/patch state/删评论/清 artifacts。
- 403 响应体统一携带 `error_code=takeover_governance_denied` + `allowed_writes` /
  `denied_writes` / `degradation`，Agent 读一次即可收敛，不再重复试错。
- 降级路径：标签/负责人/里程碑以**评论建议**、维护者手动落地；里程碑只读查重走
  `grape git-repo milestones`（`GET .../milestones`，`tk_` 可用）。

## 验收（对应 Issue Spec 评论 206166451）

- [x] 会话 token 对 `issues update` / `milestones create` 的行为有明确结论并与文档一致（维持 403）。
- [x] 实测 403 可识别（`takeover_governance_denied`）且响应体给出降级步骤。
- [x] 平台侧 API 文档（`docs/openapi/10-git-repos.md`）不再暗示 `tk_` 可写标签/里程碑。
- [x] 里程碑 `GET .../milestones` 只读入口已实测可用，文档有入口说明。
- [x] 新增测试覆盖拒绝分支（labels/assignee/milestone_id/里程碑创建）与既有放行分支（PR/评论）。
- [ ] `grape-skills` 仓 `issue-cli` 技能文档同步（跨仓，见 `plan.md` 的落地清单）。

## 非目标

- 不放开 `tk_` 对 Issue 元数据/里程碑的写权限（方案 A 待安全 owner 裁决）。
- 不改变账户/平台管理类端点权限边界。
- 不改写 Issue 正文语义与评论能力。