# Spec: Issue #7772 — coding阶段经常执行长时间阻塞

> 承接 Issue Agent 已发布 Spec；目标分支 dev。

## 目标
消除 coding 阶段频繁出现的长时间阻塞，保证 ACP 会话启动前具备可用的会话令牌，否则在启动预检快速失败并留下明确原因。

## 范围
- 任运行时引擎 ACP 会话启动前统一预检并刷新 `GRAPE_SESSION_TOKEN`，与 `GRAPE_AUTH_FILE`、任务环境快照同源同步。
- 令牌为空或无效时在事件中记录明确失败原因并按策略重试，禁止进入 401 长时间轮询。
- `env_visibility` 快照在令牌缺失时输出明确告警，`channel_ok`/`ready` 与实际注入结果一致。
- 不在范围：凭据签发/吊销策略本身、非 ACP 引擎改造、前端展示改造、历史事件回填。

## 验收标准
- 新建 coding/ACP 会话启动后 `GRAPE_SESSION_TOKEN` 非空且有效，不出现 401 MISSING_TOKEN。
- 令牌缺失/失效时在启动预检阶段被识别，事件记录明确失败原因并重试/上报。
- `env_visibility` 快照在令牌缺失时给出明确告警，`channel_ok`/`ready` 与实际一致。
- 复现事件 #308920 类场景不再长时间阻塞，现有测试通过并新增令牌预检与快照告警测试。
