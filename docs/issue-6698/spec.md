# Spec — Issue #6698 runtime 任务读取面归属校验口径统一

> 需求来源：Issue #6698 正文与 Spec 评论（id 209546705）。

## 目标

runtime 任务读取接口（detail / status / 设备任务列表 / 凭据任务列表 / 接管上下文）
对同一调用方使用同一套「任务归属可见性」判定，消除「list 可见、detail 404」的自相矛盾。

## 口径

用户面可见性四锚，单点在 `src/domains/runtime/task_access.py`：

1. 任务所有者（`agent_tasks.user_id` / `account`）；
2. 任务所在仓库成员；
3. 平台管理员；
4. 任务所在引擎凭据所有者；`credential_id=0` 的本机直连引擎按设备名
   （`engine_mounts_to_credential` 同口径）归设备所有者。任务无 runtime 绑定时
   （`runtime_id=0` 终态任务的 #4846 兜底子集），引擎归属按事件侧实例名经
   `resolve_instance_id` 解析，与两个 list 端点同源，使设备/凭据所有者对 list
   已返回的兜底行 detail/status 同样可读。

拒绝保持 `404 not found` 同形（#6083 反枚举口径不变）；拒绝原因只进指标与日志。

## 验收

- 合法归属身份（四锚任一）detail/status 200，list 出现该行；
- 非归属调用方两个 list 不出现该行，detail/status 同形 404，status 不回他人 result_text；
- 不变量：同一调用方 list 返回的每个 task_id 调 detail 均 200；
- `credential_id=0` 设备挂载路径放行；
- `grape_runtime_task_access_denied_total{reason}` 可观测。

## 范围外

巡检脚本归因逻辑、`ensure_task_access`（worker 凭据面）既有规则。