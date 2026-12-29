# Issue #8113 — 任务拆解

- [x] 实现 `.gitmodules` 逐层校验与 URL/path/深度封顶的 fail-closed 逻辑（校验当前层 → 非递归 update → 校验下一层，不使用 `--recursive`）。
- [x] 拒绝原因脱敏：仅保留 scheme/host/port，不拼接 userinfo、路径与查询串。
- [x] `_run_git` 增加 harden 模式：协议白名单、hooks/配置隔离、凭据精确域名 scoped。
- [x] 新增拒绝路径、远端交付嵌套校验、逐层更新、深度边界、DNS 解析与凭据隔离用例。
- [x] 新增套件登记进 `.github/workflows/lint.yml`。
- [x] 运行相关测试与自审查检查。
