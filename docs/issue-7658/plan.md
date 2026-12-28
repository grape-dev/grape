# Plan — Issue #7658

## 改动
| 文件 | 改动 |
|------|------|
| `src/domains/runtime/pipeline/comment_semantic_routing.py` | 强词/弱词加权定类，只命中弱词一律不定类；显式前缀直接定类；新增 `is_weak_suggestion` |
| `src/domains/runtime/pipeline/event_pipeline.py` | 评论到达时取卡片状态快照；解析 agent 发帖标记与账号名单并于等待态恢复之前短路归档；等待态弱建议评论只归档；语义改派受阶段矩阵否决（显式前缀除外） |
| `src/domains/runtime/issues_center.py` | `awaiting_input` 复用继续保留原状态，不重新武装 `active` |
| `tests/runtime/test_issue_7658_awaiting_comment_noise.py` | 分类门槛、阶段否决、等待态归档与真人回复回归 |

## 关键决策
- 弱词权重 0.5、强词 2.0、门槛 2.0；只命中弱词时不论累计分数一律不定类，强词单命中可定类，保持既有强词路由。
- 显式前缀是作者声明，直接定类，绕过弱词门槛与阶段矩阵否决。
- agent 标记与账号名单判定早于等待态恢复，避免「先翻态再拦截」；账号名单只在等待态卡片的无标记评论上兜底。
- 等待态（`awaiting_input`/`pending_review`/`failed`）弱建议评论在任意阶段都归档；选择分支（如「方案一」）与普通回复仍恢复派发。
- 路由读取评论到达时的卡片状态快照，避免等待态恢复流程改写状态后掩盖真实等待态。

## 风险
- 弱词门槛提高可能漏判真实需求：显式前缀与强词通道保留，回归用例覆盖。
- 阶段否决可能影响跨阶段改派：仅 `vod` 与等待态受限，非等待态语义细化不变。