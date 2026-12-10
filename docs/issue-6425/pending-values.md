# Issue #6425 待决策数值登记

| 数值 | 位置 | 当前状态 | 缺失的测量 | 影响面 |
|---|---|---|---|---|
| `BIND_TIMEOUT_MS`（补绑请求超时） | `src/api/frontend/app/src/views/ReposView.vue` | `<undecided: 需要上游 P95 与前端超时预算实测>`，暂用 15000 并集中为具名常量 | 上游 `PUT /repos/*/{bot-token,host-user}` 的 P95 时延；前端其余请求超时预算口径 | 仅影响补绑/换 Token 的前端等待时长；超时后用户可重试，无数据写入风险 |
