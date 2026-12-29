# 需求文档：Issue #7747 enqueue_task 路由参数缺失导致 CREATE_TASK_FAILED

> 来源：Issue #7747 与 Issue Agent 已发布 Spec（Issue 评论）。基线分支：weekly-mys。

## 目标
`enqueue_task` 在 `runtime_id` 无效应且 `pool_agent_type` 为空时不再抛出裸 `ValueError` 并被记为 `CREATE_TASK_FAILED`；优先回退场景绑定引擎池，回退不可用时返回结构化 dispatching 错误。

## 范围
- 派发路由解析出口校验 `runtime_id` / `pool_agent_type` 至少一项有效（`runtime_id=0` 且 `pool_agent_type` 为空视为缺失）。
- 缺失时回退场景绑定引擎池；不可用返回结构化 dispatching 错误。
- `enqueue_task` 入口参数校验与结构化错误码，保留既有显式 `runtime_id` 与池路由路径语义。
- 事件管道识别结构化 dispatching 错误，记录可诊断错误码而非笼统 `CREATE_TASK_FAILED`。
- 单测覆盖 `runtime_id=0` 且 `pool_agent_type` 为空、回退池与结构化错误两分支。

## 出范围
不重设计派发决策/引擎选择策略，不改设备/引擎健康判定，不改对外接口字段与库表。

## 验收标准
- [ ] 路由缺参优先回退场景绑定引擎池，不可用返回结构化 dispatching 错误；
- [ ] `enqueue_task` 入口禁止裸 `ValueError` 冒泡为 `CREATE_TASK_FAILED`；
- [ ] 显式 `runtime_id` 直投与 `runtime_id=0` + 非空 `pool_agent_type` 池路由兼容；
- [ ] 新增单测覆盖上述分支并通过，既有相关测试通过。