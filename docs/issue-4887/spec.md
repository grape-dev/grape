# Issue #4887 — 需求文档（Spec 引用）

> 权威 Spec：Issue #4887 评论 204739692（Spec Document v2）。
> 目标分支：`weekly-mys`。本文只记录本仓实现所对齐的验收点，避免与 Issue 正文漂移。

## 目标
A2A 派发/事件路由不再因 `vcs_cards` 端口未绑定或 `src.api.pipeline_status` 模块缺失
表现为无归因的 `PortNotBound` / `Unexpected server error`。

## 验收
1. 同类失败在事件详情中可见具体端口名/模块名与堆栈摘要；
2. `vcs_cards` / `pipeline_status` 缺失不再表现为无归因的通用 500；
3. 导入缺失在运行进程启动期 fail-fast，打包期拦截漏列模块；
4. 回归 webhook/派发/重派/worker 启动链路，无 schema 变更；
5. #4484（pipeline 端口）/ #4506（engine health 模块）同类缺失走统一自检出口。