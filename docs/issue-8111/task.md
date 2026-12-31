# Issue #8111 — 任务拆解

- [x] 新增平台管理员鉴权依赖与 runtime 可见性判定基础函数。
- [x] 收紧任务 cancel/converge-event 写权限校验（仓库写权限或任务属主可见性）。
- [x] 收紧 runtime 凭据、sessions、标签与 refresh-skills 的跨租户访问。
- [x] 收紧仓库诊断接口的跨用户访问。
- [x] 补充跨租户拒绝与属主放行回归用例并登记 CI。