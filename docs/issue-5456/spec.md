# Issue #5456 — custom_fields 密文字段一致注入与可区分缺失信号（承接既有 Spec）

> 本文件为仓库内落地记录，需求 Spec 已由前序 Issue Agent 发布在 Issue #5456 评论中，此处不重复收敛、不改写口径。

## 根因（复审后如实收敛）
- 注入循环本身不按 `is_secret` 分支，密文与非密同构写入 `env_extra`（base 已一致）。
- 原始「密文未注入」来自**任务更新链路**：页面回显密文占位（空值 / `********`），
  更新任务时直接把空值落库 → 注入得到空字符串，与同级非密字段相比表现为丢失。
- 修复点：autopilot 更新时按 `keep_value` / 密文占位保留库内旧值；并新增注入审计
  与只读自查，供区分「未配置」与「已配置但注入链路丢失」。

## 目标
- 场景/自动化任务 `custom_fields` 中 `is_secret=true` 的密文字段与同级非密字段一致注入任务环境。
- 字段缺失时返回可区分原因码：`scene_custom_field_not_configured`（未配置）/ `scene_custom_field_injection_lost`（已配置但注入链路丢失），附字段名。
- 提供只读自查/服务端字段级审计；任何输出不含字段值（密文与非密一致脱敏）。

## 原因码产出路径（复审后调整）
- `scene_precheck` 是**注入前**的静态校验，不掌握最终 env，故不再登记这两个原因码
  （已删除死注册，避免永不触发的开关面）。
- 原因码由注入阶段审计（`event_pipeline` / `scheduler` 的 WARNING 只因「丢失」触发）、
  只读自查接口 `GET /api/runtime/tasks/{task_id}/env-audit` 与任务失败收尾共同产出。
- 自查接口按任务来源读取 configured：`is_autopilot_issue_ref` 判定为 autopilot 时
  直接由 `autopilot-<字母>` 还原任务 id 读 `autopilot_tasks.custom_fields`（不依赖
  `autopilot_executions.agent_task_id` 回写，也跳过 default 场景回退）；direct/remote
  两条派发路径现均回写 `agent_task_id`。`fields` 必填，不再枚举全部场景字段。
- 配置来源读取失败时字段状态标 `unknown` 并在响应带 `degraded/degraded_reasons`，
  不把「读不到」谎报为「未配置」。`env_extra` 解密失败（未知 kid/密钥环拒绝/缺 crypto/坏明文）
  同样计入降级（`env_decrypt_unavailable`），已配置字段标 `unknown` 而非 `injection_lost`。
- 配置了但注入侧会主动跳过的非法大写/保留名字段归类为 `rejected`
  （`scene_custom_field_rejected`），与「未配置」「注入丢失」区分，避免存量脏数据误报。
- 任务失败收尾（fail / complete 非 0 exit）返回 `env_audit`：`reason_code` + 丢失字段名
  + 降级原因，不含字段值。

## 验收标准
- [x] 密文字段与非密字段一致注入（更新链路不再静默清空密文旧值，含端到端回归）。
- [x] 缺失原因可区分，附字段名且不含敏感值。
- [x] worker 可通过只读自查或服务端审计判断注入状态。
- [x] 自查按任务来源读配置、按 scope 过滤、空值不判丢失、`fields` 必填。
- [x] 新增测试覆盖一致注入、两类原因码、脱敏、scope/空值/autopilot/lost 日志。
- [x] autopilot 来源不再误报：覆盖默认场景回退与 direct 无 agent_task_id 两种形态。
- [x] 失败返回可区分原因：fail / complete 非 0 带 `env_audit`；读取降级标 `unknown`。
- [x] env 解密失败形态有测试：已配置字段标 `unknown`，不误报 `injection_lost`。
- [x] 非法/保留名字段审计归类 `rejected`，不计入 `injection_lost`。
