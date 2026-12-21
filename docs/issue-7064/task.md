# Task: Issue #7064

- [x] T1 `GRAPE_GIT_DIR` / `GRAPE_WORKTREE_DIR` 统一注入 worktree 根，单点出口。
- [x] T2 装配后 `rev-parse --is-inside-work-tree` 自检，落 env 标记。
- [x] T3 自检 `missing` 降级工作区缺失；`recovered` 不判 absent。
- [x] T4 错挂/冲突/缺失分支清空两变量，避免残留。
- [x] T5 单测覆盖两变量注入与自检 ok/recovered/missing 路径。
- [x] T6 文档标注两变量语义边界。