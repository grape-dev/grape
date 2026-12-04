# Spec: Issue #6027 — issues detail pipeline.segments 状态滞后 + events list issue 参数别名

> 目标分支：weekly-mys | 评级：ready | 来源：Issue #6027 官方 Spec（issue agent 发布）

## Objective
- 让 `grape issues detail` 返回的 `pipeline.segments[].status` 与 events 真实终态一致，
  同一 seq 在 `issues detail` 与 `events list` 中状态同值（completed/failed 同步，不再滞留在 running）。
- 统一 `events list` 的 issue 过滤参数命名：新增 `--issue_number`（`issue_number` query）作为
  `--issue` 的兼容别名并保留 `--issue`，与 `issues` 组命名对齐。

## In Scope
- `issues detail` / `issues pipeline` 的跨域（archive + live）segments 合并以 live 为权威。
- `events list` 增加 `issue_number` query 别名（互斥冲突校验）。
- 接口/命令文档注明状态权威来源与参数别名。

## Out of Scope
- 不改事件存储结构，不引入新状态机；不做前端/看板改动。
- 不改写历史数据（读侧以 events 表为权威，不落库自愈）。

## Acceptance Criteria
- [x] 已终态事件（completed/failed）在 `issues detail.pipeline.segments[].status` 与
      `events list` 中同值；同一 seq 只出一段，archive 快照的 `running` 不再覆盖 live 终态。
- [x] `events list --issue N` 与 `events list --issue_number N` 过滤结果一致（兼容别名）。
- [x] 两参数同传且归一后不一致 → 400（不静默取其一）。
- [x] 帮助文本/文档明确状态权威来源与两种参数名。
- [x] 现有测试通过；新增回归测试覆盖上述两条。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 合并改动影响 detail 性能 | Med | 仅内存索引去重，无新增 DB 查询 |
| 别名兼容引入参数冲突 | Low | 归一后不等显式 400 |

## 关键设计决策
- 状态权威口径：live（events 表）为权威，archive 档案只是写入时点快照 → 同 seq 用 live 段整体替换。
- 参数命名：`--issue_number` 为兼容别名（非规范名迁移），保证存量脚本 `--issue` 不破坏。