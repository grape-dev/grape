# Spec: Issue #4133 — issue_comment 派发按 comment id 幂等去重

> 来源：Issue #4133「Spec Document」评论（issue agent 已评级 ready；本文为开发侧对齐稿）。

## Objective
- **要构建什么**：平台 `issue_comment` 派发面按 `comment id` 做幂等去重——同一 comment
  对同一 `(仓库, Issue, Agent)` 只派发一次；已派发/已应答过的 comment 重复触发时幂等
  跳过并留痕；同链已出现更晚的同作者或止链声明评论时，旧件派发丢弃（stale）。
- **为什么**：qa-cli 在 gitcode:VodTeam/VOD-Project #247 评论链上自 comment 203217493
  起被多轮重复派发；qa 已发布止链评论后平台仍按同链派发，qa 只能重复应答，每轮仅
  登记零变更读数，持续消耗轮次与 token（反馈ID 1122，任务 t_b141763caad0）。
- **成功标准**：同一 comment id 每 `(仓库, Issue, Agent)` 仅派发一次；止链后同链不再
  被迫重复应答；事件重试/回放不产生二次派发；判定可取证。

## 现状与缺口
- #4088 已有 `(repo, agent, comment_id)` 派发守卫，但**窗口 3600s 过期后放行**：已有
  应答记录的评论在窗口外再投/重派仍会重新拉起 Agent。
- #5480 语义指纹与事件 `comment:<id>` 幂等键同样以窗口或可重试终态为准，未覆盖
  「窗口后的旧件回放」。
- 同链陈旧件没有判定：更晚的同作者评论或止链声明评论已存在时，旧件仍会派发并让
  Agent 应答。

## 范围
### In Scope
- `issue_comment` 派发前以 comment id 与来源 comment id 为键的**不过期**幂等：已派发
  （绑定事件非 failed/cancelled/timeout）即短路为 `comment_dispatch_ledger_duplicate`，
  不建任务段。
- 入口登记每条评论事实（平台评论时间、作者、来源 comment id、是否止链声明），派发判定
  时据此识别同链旧件：同一评论链（按来源 comment id 回溯到根评论判定）存在更晚的同作者
  或止链声明评论 → 判 `comment_dispatch_ledger_stale` 丢弃；跨链不误伤。
- 判定留痕：`event_skipped.detail` 含 `comment_id` 与 `decision`，日志同源。
- 重派侧同样拒绝复活已派发/stale 的 comment。

### Out of Scope
- 不改 qa-cli / 各 Agent 的文本层止环判定（本单只解决派发面）。
- 不合并同族已收敛项：#4088（event_seq 重试回执幂等）、#4090（元评论自环）、
  #4077（bot 自身评论再派发）、#4110（旧件回放/镜像环）。
- 不重构派发链路整体调度；不动设备/引擎运行时能力门禁。

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 去重键粒度 | 正文哈希/事件序号 vs comment id | `comment_id` + `source_comment_id` + 仓库/Issue/Agent | 正文可重复、序号随重试变化；comment id 是平台稳定唯一标识，来源 comment id 标识同链归属 |
| 幂等有效期 | 1h 窗口 vs 不过期 | 不过期（绑定事件失败/取消/超时方可接管） | 窗口过期正是同链旧件被再次派发的缺口 |
| 陈旧件判定 | 不判 vs 按同链更晚评论 | 更晚同作者或止链声明 → stale | 止链后旧件再派发是本次根因 |
| 落地位置 | Agent 侧自判 vs 派发面 | 派发面（本仓） | 服务端职责，Agent 侧已无文本手段 |
| 止链识别 | 语义模型 vs 保守文本 | 链语义标记且正文不含问句；不确定放行 | 保守可测，避免误伤正常追问 |

## Affected Modules
| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `src/domains/runtime/comment_dispatch_ledger.py` | 新增 | 评论事实登记 + 幂等/陈旧判定 |
| `src/domains/runtime/migrations/comment_dispatch_ledger.py` | 新增 | 建表迁移（存量库生效） |
| `src/domains/runtime/pipeline/event_pipeline.py` | 修改 | 入口登记评论事实；派发闸门接入 |
| `src/domains/runtime/pipeline/redispatch_flow.py` | 修改 | 重派侧拒绝复活已派发/stale 评论 |
| `src/api/db_setup.py` | 修改 | 注册建表迁移 |
| `tests/runtime/test_issue_4133_comment_dispatch_dedupe.py` | 新增 | 幂等/止链/旧件/重派回归 |

## Acceptance Criteria
- [ ] 同一 `comment_id` 在同一 `(仓库, Issue, Agent)` 下只派发一次；重复触发返回幂等跳过并留痕。
- [ ] qa 发布止链评论后，同链旧件不再被派发（回归 comment 203217493 场景）。
- [ ] 去重键包含 `comment_id`（含来源 `source_comment_id`，非仅正文哈希/事件序号）；事件重试或回放不产生二次派发。
- [ ] 同链旧件在存在更晚同作者/止链声明评论时被丢弃或标记 stale，且不产生 Agent 应答事件；跨链评论不误伤。
- [ ] 幂等/丢弃判定结果可通过事件或日志字段（含 `comment_id` 与判定）取证。
- [ ] 现有测试通过；新增测试覆盖上述场景。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 幂等键过粗误伤正常评论 | High | 键含 comment_id，仅同评论同 Agent 命中 |
| 窗口取消导致账本增长 | Low | 一条评论一行，随 Issue 评论量线性；可后续按 Issue 关闭清理 |
| 止链判定误伤正常追问 | Med | 需链语义标记且正文无问句；不确定按正常派发 |
| 时间戳缺失导致旧件判不出 | Med | 当前评论缺平台评论时间时不判陈旧（按正常派发，不乱杀）；观察行缺失时间仅以观察时刻登记排序 |