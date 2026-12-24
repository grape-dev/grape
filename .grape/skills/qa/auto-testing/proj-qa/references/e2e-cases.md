# E2E 与反幻觉（proj-qa 参考）

## 一、用例设计法（3 个，不固定套路）

从 requirement 推导，三个维度各取一个：

| 维度 | 问法 | 例 |
|---|---|---|
| 主路径 | 最典型的一次输入能否跑完 | 明确需求 → 直接建场景 |
| 边界 | 最容易被忽略的合法输入 | 2 站场景 / 无 sre 站 / 超长需求 |
| 负路径 | 该拒绝/该停的是否真停 | 非本域需求 / 缺变量 / 超 6 站 |

要求：每个用例有 `input / expected / evidence`；只跑不改（不改被测场景）。

## 二、证据清单（缺一不算 PASS）

**构建期证据（qa 必须自己拿到）**

- 预演实例：`scenes detail` 的 `nodes[].resolvable` / `scope_check.ok` / `skill_id` / `engine status`——**用 `.scene-build/preview.json` 里的 `scene_id`**，先跑 `scripts/check_preview.py` 退出 0
- 任务：Issue 号 + `pipeline` 终态 + 事件 seq 连续（`scene_id` = 预演实例 id）
- 产物：仓库文件路径存在（git ls-tree 或 PR diff）、技能包与 head 逐文件一致
- feedback：Issue 号 + 标题前缀 + 标签

**发布后证据（`deferred(post_publish)`，交 sre，不算 qa 阻断）**

- 正式场景：`scenes detail --scene_id {正式 id}`
- 发布入口：`deploy url get` 回读一致
- 推荐规则：`repos scene recommend config get` 回读含目标 rule
- PR 订阅：`scenes list` 的 `pr_subscription_enabled` 与请求一致

> 口径：qa 在发布**之前**跑，正式场景还不存在。把「正式场景未建」当 blocker 会让链路空转（REJECT → coding 重做 → 场景仍不存在）。

## 三、反幻觉四条

1. **只认回读**：agent 自述“已完成/已上传”不算，必须 `skills detail` / `scenes detail` 回读。
2. **数字对得上**：PR 里写的文件数 = diff 文件数；skill_id 与节点一致。
3. **路径对得上**：声明的产物路径必须存在；不存在即 REJECT。
4. **时间对得上**：pipeline 事件时间与评论时间不矛盾。

## 四、分项 verdict（多交付项）

```json
"deliverables":[{"id":"A","pass":true},{"id":"B","pass":false,"why":"缺响应式检查"}]
```
总 result 取最差项；禁止把 A 的证据挪给 B。

## 五、CONDITIONAL 的正确用法

只在“无法自动回验”时使用（如定时任务需 JWT、外部系统不可达），并写清：
- 缺什么证据
- 谁在什么时候补
- 补不上是否阻塞上线

## 六、预演实例 E2E（A 方案：coding 建预演，qa 跑 E2E，sre 转正/建正式）

| 步 | 谁做 | 命令/证据 |
|---|---|---|
| 建预演实例 | coding | `preview_scene.py` → `.scene-build/preview.json`（`scene_id` / `nodes[].resolvable`） |
| 证据校验 | qa | `check_preview.py --preview .scene-build/preview.json --repo …` 退出 0 |
| 实例回读 | qa | `scenes detail --scene_id {preview_id} --repo …`，逐节点 `resolvable=true` |
| E2E ×3 | qa | `issues create --json '{…,"scene_id":"{preview_id}"}'` → `issues pipeline --number N` 轮询终态 |
| 转正/建正式 | sre | 有 preview 且无正式名 → `scenes update --scene_id {preview_id}` 原地改名转正（不新建实例）；正式名已存在 → `scenes create`/`update` 正式场景 |
| 发布后回验 | sre | 正式 `scenes detail` / `deploy url get` / `recommend config get` / 冒烟 3–5 例 |

三条硬约束：
1. **qa 只用 preview 的 `scene_id`**：不猜正式场景、不自建第二个测试场景顶替。
2. **正式场景不存在不算 blocker**：写 `deferred[]`（owner=sre）。
3. **preview 用词固定 `{name}-preview`**：sre 转正后该 id 变成正式场景，链路里不会出现两套节点定义。

## 七、REJECT 回帖模板

```markdown
[QA Agent] REJECT · Issue #N
## blocker
- B1：{现象} ｜ 证据：{命令输出/路径} ｜ 期望：{requirement 条款}
## 已通过
- C1 静态：findings=0
## 下一轮
- 修 B1 后重新验收（本轮 1/2）
```