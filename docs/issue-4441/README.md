# Issue #4441 交付物：Grape IAM 架构设计

> 目标分支：`arch-weekly-11-yaw`（跨流水线基线）
> 对应 Spec：Issue #4441 评论 `203926760`（Spec v2）与 `203926781`（修订说明）
> 基线提交：`17dc946cc40d573754977adcc724b54088be9f97`
> 交付边界：仅架构设计文档；不落建表 DDL、不修改运行代码、不产出迁移脚本。

## 文档清单

| 文件 | 内容 | 对应验收 |
|------|------|----------|
| [`grape-iam-architecture-design.md`](./grape-iam-architecture-design.md) | 《Grape IAM 架构设计》主文档：阿里云 IAM 参考架构映射、目标分层架构、判定链路、数据模型分域、DDL 待裁定结论、高扩展性论证、现状映射摘要、判定语义差异、分阶段落地、风险与验收自检 | Spec v2 §4–§12 全部验收项 |
| [`appendix-a-iam-ddl-catalog.md`](./appendix-a-iam-ddl-catalog.md) | 31 张 `iam_*` 表逐表字段级对照清单（字段、类型/约束、注释、主键、唯一键、索引、关系、消费方、扩展点） | 31 张表逐表无失真 + 11 分域 |
| [`appendix-b-current-state-mapping.md`](./appendix-b-current-state-mapping.md) | 基线 `arch-weekly-11-yaw` 的 `src/domains/mgmt/auth/` 全部 29 个有效条目逐条现状映射与差距清单（覆盖 Spec v2 所列 24 条） | 29 条现状逐条映射 |

## 快速结论

1. **设计基调**：以阿里云 IAM/RAM 为参考架构重新设计，不做概念照搬；以 31 张 `iam_*` DDL 为逻辑数据模型基线，逐表保留，不擅自缩减。
2. **现状基线**：`grape-account`（`grape_accounts` + `external_identities`）是自然人身份主数据源与迁移输入；`iam_user` 是 IAM 域内投影与映射，不双写自然人主数据。
3. **统一判定**：唯一 decide 入口，输入契约扩展为 v2（信任、SCP、会话、租户、上下文），外部仍维持 allow/deny/readonly 三态；内部新增可诊断的 `indeterminate` 原因并统一映射 deny。
4. **实质性变更**：严格等值 scope 升级为 org/repo/user 层级继承 + OU 祖先链；采用「双读期 + level-0 等值保留 + ENFORCE on/off 对拍」控制越权风险。
5. **落地顺序**：P1 账号与主体底座 → P2 策略与判定接入 → P3 凭证、会话与治理 → P4 多租户与仓库/资源授权深化；横切审批、快照、生命周期随批次接入。
6. **交付边界**：本目录只有设计文档；6 项 DDL 待裁定项已在主文档 §7 给出明确结论与落地方式。