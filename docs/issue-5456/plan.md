# Issue #5456 实现方案

## 单一审计口径
- `src/kernel/scene_custom_env.py` 新增字段级审计函数与两个原因码常量，输出仅 name/status/reason_code/is_secret。

## 注入链路
- `event_pipeline._inject_scene_env`：密文/非密同构写入 env_extra；对适用于当前 agent 的合法字段做审计，丢失项输出单条 WARNING（仅字段名）。
- `scheduler._execute_autopilot_agent`：autopilot custom_fields 同口径审计；保留原有单条注入汇总。

## 缺失信号
- 原因码由注入审计实际产出（非静态 precheck 死注册）：丢失项单条 WARNING。
- 新增只读接口 `GET /api/runtime/tasks/{task_id}/env-audit`（worker 凭据授权）：
  - configured 按来源取：`is_autopilot_issue_ref` 合成键直接还原任务 id 读
    `autopilot_tasks.custom_fields`（同时 direct/remote 均回写 `agent_task_id`）；
    非 autopilot 才读场景 `advanced_options.custom_fields`（不把 default 回退当配置）；
  - 按 scope 过滤场景字段，scope 不适用标 `scope_excluded`，不算丢失；
  - env 存在但值为空标 `injected_empty`，不算丢失；
  - `fields` 必填，只审计显式请求的字段，不枚举场景全部字段；
  - 配置读取失败标 `unknown` + `degraded_reasons`，不谎报未配置；fail / complete
    非 0 收尾返回 `env_audit`（reason_code + 字段名，不含值）。
- 掩码/空值保留旧值抽 `scene_custom_env.preserve_custom_field_values`，
  autopilot 与 scenes 共用同一口径。

## 防止密文被清空
- autopilot 更新 custom_fields 时，`keep_value=true` 或 `is_secret` 且值为空/`********` 时保留库内旧值（对齐场景保存口径）。
