# Issue #7722 任务拆解

- [x] 空仓探测与分支 tip 解析区分 `empty_repo` / `target_branch_not_found`
- [x] 基线解析器与派发卡片/env 传播 `empty_repo`，清除 unresolved
- [x] 预检/增量门禁与 push 快照校验识别 `empty_repo` 并支持首次 push 后恢复
- [x] 回归测试：远端无引用、非空仓缺分支、首次 push 后恢复、prompt/env/门禁
- [x] 相关测试回归通过
