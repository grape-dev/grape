# Issue #7000 · 方案设计

## 判定基座

分流真源只有一处：网关。因此修复不改进程职责，也不做应用层反代——mgmt 只补「说清楚
为什么不该打到我这」的响应，真正的改道由 nginx location 完成。

## 探针：为什么必须换成显式角色断言

现有探针用「目标进程 GET 该路径的返回码」判归属：404 = 无该路由，其余 = 有。mgmt 补齐
结构化 405 兜底后，认领路径的 GET 从 404 变 405，启发式会把 mgmt 判成路径拥有者，漂移
从此恒绿。这不是理论风险，`tests/api/test_route_contract_probe.py` 里的四桩现场可复现：
去掉断言后探针输出 `RESULT: PASS`（退出码 0）。

因此断言改成只看 conf 解析结果：`pick()` 选出目标端口 → 端口映射角色 → 必须是 `worker`。
判定与进程存活、GET 返回码都无关，兜底怎么改都不会让它失明。

角色映射补 `grape_mgmt/grape_event/grape_worker/grape_insight`：`nginx-grape-cluster.conf`
用的是短名上游，缺了别名时集群模板每条规则只能解析成未知角色，认领断言在该口径下等于跳过。

## 网关模板：锚定而非顺带命中

原规则用 `.../tasks/claim` 作正则分支且未加 `$`，靠前缀顺带覆盖 `claim-bound*`。一旦有人
给分支加锚定或新增同族变体，认领就静默掉回 `location /`。改为独立 location，4 条路径
`(claim|claim-bound|claim-by-tag/[^/]+|claim-by-tag-bound/[^/]+)$` 显式列全并锚定。

另外三套模板（compose / four-process / cluster）走 `location /api/runtime/` 前缀整体指向
worker，已覆盖这 4 条；由探针的模板矩阵用例锁定，不再各自核对。

## mgmt 兜底：结构化、可改道、不接管

`include_in_schema=False` 的 POST 兜底，回 405 + `error_code` + worker 上游地址 + v2 uid
替代入口。三条边界：不进 openapi（不新增 operationId）、不动既有 GET、不把 runtime 协议
端点注册回 mgmt。

worker 上游地址取 `GRAPE_WORKER_URL`，缺省 `http://127.0.0.1:8083`（与路由契约探针的生产
端口口径一致）。网关模板的 worker upstream 是本机测试端口（`38082`/`38083`），部署端口与
缺省值不一致时用环境变量指定实际上游。

## 与相关单的边界

#6986（PR #3894，pipeline handoff 的 mgmt→event 代理）与本单共用「mgmt 裸 405」口径，但
对象不同：本单只认领路径，handoff 仍走其自身实现。#6994（PR #3898）改认领未命中的语义，
本单只判分流归属，验收口径不重叠。