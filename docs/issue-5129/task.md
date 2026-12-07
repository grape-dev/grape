# Issue #5129 任务拆解

- [x] 入口锚点校验放宽 + 无锚点可读 4xx
- [x] PR 维度事件创建（`#pr_<n>` + `pull_request`）
- [x] PR 锚点防回声（活跃事件 + 原子落库门禁）
- [x] 派发锚点与 PR 上下文注入
- [x] 新增测试：PR 锚点放行 / 无锚点 4xx / 防回声 / issue 路径回归
- [x] 更新旧测试 `test_a2a_pr_number_alone_rejected` 语义
