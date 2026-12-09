# Issue #6023 Spec：业务 API 注入守护在公网基址上稳定判定可达性

> 复用 Issue 评论 207886138 已发布 Spec，本文件为编码期落盘摘要。

## 目标

让 `prompt_builder` 的业务 API 注入守护在公网基址上稳定判定可达性：地址正确时
不误报，地址误配时能明确报错；恢复 #3766 引入的保护能力，消除 1 小时 18 条 ERROR 刷屏。

## 现状

- 候选探测链 `health → /openapi.json → /api/issues/mine` 共享 `_BUSINESS_PROBE_DEFAULT_TIMEOUT = 1.0s`；
  公网 TLS + 网关往返常超出该预算，后续探针被跳过，守护恒判不可达。
- `/openapi.json` 在公网返回 403 HTML，本就不应作为可达性判据。
- 失败一律 `ERROR`，且每次 prompt 构建都重新求值，同一 trace 重复输出 2~3 条。

## In Scope

- 探测预算与短路顺序（默认预算 ≥3s；`/api/health` 2xx 即短路，默认不探 `/openapi.json`）；
- 判定口径（health 2xx 可达；`/api/issues/mine` 返回 401 鉴权 JSON 亦视为可达）；
- 失败日志分级（默认 WARNING，含候选基址/阶段/耗时/错误类型；strict 或同基址连续 N 次失败升 ERROR）；
- 失败缓存（同基址 60s）与同 trace 失败日志去重；
- 单元测试。

## Out of Scope

- 不改 #3766 的候选链来源与地址解析优先级；
- 不改 admin 前端与网关路由配置；
- 不新增外部依赖。

## Acceptance Criteria

- [ ] 公网 TLS + 网关往返超过旧 1s 预算时仍判可达，不再输出 `no reachable business API candidate`（外层日志）。
- [ ] 默认链路不依赖 `/openapi.json`；`/api/health` 返回 200 即短路判可达。
- [ ] 探测失败默认 WARNING，含候选基址/阶段/耗时/错误类型；strict 或同基址连续 N 次失败才 ERROR。
- [ ] debug/诊断可按阶段区分「地址误配」与「探测超时」。
- [ ] 同一 trace 多次构建不重复输出同一失败日志。
- [ ] 新增单测覆盖慢预算、失败缓存与去重。
- [ ] admin 前端误配仍能明确报错，#3766 保护能力不丢失。
- [ ] 现有测试全部通过。