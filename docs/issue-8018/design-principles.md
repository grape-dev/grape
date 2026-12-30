# Issue #8018 设计原则（AgentSphere 后端沉淀）

> 适用：新增云沙箱 backend / 接入第三方 SDK / 修改 sandbox 运行时。
> 每条原则都给出“怎么落地”和“怎么检查”，避免只写在文档里。

## 1. Worker pull only（无反向调用）

**原则**：任务领取、引擎探测、heartbeat、进度/结果上报，全部由 worker 出站发起；server 只入队（DB）和读库。任何“server 主动调 AgentSphere / 调 worker”的设计都不引入。

**落地**：`claim` / `claim_probe_job` / `report_*` 只在 `cloud_worker` 进程；管理面接口只返回本地 schema 或入队 job。

**检查**：`grep` server 模块（`src/api`、`src/domains/mgmt`）不得出现 adapter 的远程方法调用（`create/exec/health/probe/list/kill`）。

## 2. 通用层对扩展关闭（OCP）

**原则**：新增 backend 只在自己的文件/子类里实现，不往 `cloud_base.py` / `api.py` / 其他 backend 里加“只为一个后端服务”的逻辑。

**落地**：AgentSphere 用 Mixin + 自有 `_agentsphere_schema.py` + 自有常量；通用层只允许“默认关闭、对所有后端无行为变化”的扩展点（如 `_should_reraise`）。

**检查**：`git diff origin/dev -- backends/devbox.py backends/cubesandbox.py api.py` 为空；`cloud_base` 的新增仅限 hook。

## 3. 能力用 Protocol 表达（ISP + DIP）

**原则**：能力判定用窄接口 + `isinstance`，不用字符串属性/`getattr` 猜；接口方法只表达一件事。

**落地**：`GitProxyRepoConfigurer.configure_git_proxy(proxy_base, credential)`；executor 依赖该 Protocol，不依赖具体 backend。

**检查**：新增能力先定义 Protocol；`grep supports_xxx` 不应出现在分派逻辑里。

## 4. 子类签名与基类一致（LSP）

**原则**：覆盖基类方法时不得要求调用方多传参数；需要额外输入时用独立的 capability 方法。

**落地**：`configure_repo(repo_url, bot_token, work_branch, username)` 三后端一致；额外凭据走 `configure_git_proxy`。

**检查**：子类方法签名集合是基类的超集（只允许新增独立方法，不允许改覆盖方法签名）。

## 5. 跨切面决策用模板方法，不复制算法

**原则**：基类算法只保留一份，子类只覆盖决策点；禁止整段复制 `health()/kill_sandbox()` 之类的方法。

**落地**：`CloudProviderBase._should_reraise(exc)` 默认 `False`；AgentSphere 覆盖为“编程错误直抛”。

**检查**：同一算法若出现两份实现，必须收敛成 hook；hook 默认值必须保持既有后端行为。

## 6. SDK 缺能力：Strategy + Factory，而不是绕过抽象

**原则**：厂商 SDK 没有的能力（模板列表等），用“接口 + 多实现 + 组合根选择”补齐；未来 SDK 支持时只换实现。

**落地**：`TemplateCatalog`（`SdkTemplateCatalog` / `ControlPlaneCatalog`），`build_template_catalog()` 能力探测后二选一；`AgentSphereClient` 支持注入 factory。

**检查**：调用点只依赖接口；新增实现不改调用方；REST 兜底必须走统一审计/错误分类。

## 7. 契约以真实 SDK 为准，Fake 必须同形

**原则**：Fake/单测不得自定义 SDK 形状；真实行为（PTY 三元组、kill False、`SandboxInfo.name`、connect 不按 sandbox_url 路由、前台非零抛异常）必须有契约用例。

**落地**：Fake 按 e2b 2.42 语义实现；新增后端先写“契约矩阵”，再写代码。

**检查**：升级 SDK 版本时先跑契约用例；Fake 中不得出现真实 SDK 不存在的字段/路由。

## 8. 错误语义：编程错误必须暴露，瞬态错误必须分类

**原则**：`TypeError/AttributeError/...` 这类“我们写错了”的异常直接上抛；超时/429/5xx/404 才进入分类与重试/降级；已不存在的资源按幂等成功处理。

**落地**：`_PROGRAMMING_BOUNDARY_ERRORS` + `_should_reraise`；`kill` 的 absent 语义（killed/absent 审计可区分）。

**检查**：新增异常分支先判断“这是契约错误还是平台瞬态”；不得把编程错误包装成 unhealthy/False。

## 9. 凭据最小化

**原则**：每沙箱 token、一次性 `gcred_`、askpass 刷新；不把上游长期 VCS token 落进沙箱。

**落地**：`_agentsphere_e2b_token`（事前/事中/事后）；executor 只对 `GitProxyRepoConfigurer` 签发一次性券。

**检查**：审计/日志不得出现凭据；SDK 私有属性注入必须有 `verify()` 兜底与版本锁定。

## 10. 运行参数固定化，文档与代码同口径

**原则**：分页/轮询/超时/令牌桶/ACP 阈值用模块常量，不提供 env 覆盖；文档不得写“可配置/可关闭”的过期描述。

**落地**：常量集中在 `_agentsphere_common.py`；`.env.example` 不登记 AgentSphere 参数。

**检查**：文档出现“默认 SDK true / 可 env 调参 / 可关闭”等词时，必须与代码逐条核对。

## 11. 能力声明必须闭环

**原则**：MANIFEST 声明一个能力，必须存在生产调用方与可观测结果；否则不声明（YAGNI）。

**落地**：`list_templates` 已接控制面代理；若没有消费方，先摘声明再接实现。

**检查**：新增 capability 时同时提交“谁调用、在哪暴露、失败怎么报”。

## 12. 部署前提显式化

**原则**：pull 模式只解决“任务怎么到 worker”；沙箱内的 agent 仍会直连 Grape（VCS/Issue/A2A），部署必须放行沙箱出口。

**落地**：架构文档写明 SG/出口 IP 要求；`_probe_sandbox_egress` 显式探测而不是隐式失败。

**检查**：E2E 前先确认 worker 出口与沙箱出口两条放行。