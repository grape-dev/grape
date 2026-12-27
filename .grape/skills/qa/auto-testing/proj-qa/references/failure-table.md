# 故障决策表（proj-qa）

## 七、故障决策表

| 故障 | 动作 |
|---|---|
| `scenes detail` 404（**preview** 实例） | coding 没交付预演实例 → REJECT，写明缺 `.scene-build/preview.json` 或 id 不可用 |
| `scenes detail` 404（**正式**场景） | 正常现象（发布还没发生）→ 记 `deferred(post_publish)`，**不阻塞、不 REJECT** |
| preview 节点 `resolvable=false` / `scope_check.ok=false` | REJECT 回 coding（技能未上传或 scope 不是 repo），附节点与 skill_id |
| 正式场景 / 入口 / 推荐规则 / PR 订阅未生效 | 一律 `deferred(post_publish)`，交 sre 冒烟回验 |
| pipeline 卡 running >20 分钟 | 记 deferred，判 CONDITIONAL，不伪造 PASS |
| 变量缺失 | 回帖列清单，判 CONDITIONAL（阻塞在变量） |
| 产物路径不存在 | REJECT（真实性不通过） |
| feedback 不出现 | REJECT 或 CONDITIONAL，取决于是否内置 |
| 长时间无输出被 requeue | 先发接单评论；到 20 分钟出 CONDITIONAL，不静默长跑 |
