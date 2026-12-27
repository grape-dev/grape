# 不可信内容防护：优化方案与测试数据用例

## 1. 数据来源与使用边界

本文件中的测试数据只来自两类：

1. 本仓库真实数据：`grape-dev/grape` 仓库通过公开 GitCode API 拉取的 issue 和 issue 评论；
2. 我们自行构造的合成用例：测试代码中明确写出的正常文本、恶意 payload、控制字符、伪造边界标记等。

不使用、不冒用其他组织、其他用户或第三方的私有数据；不把他人报告中的样本冒充成本仓库实测结果；不记录真实身份、账号标识、凭据或内部地址等敏感信息。后续新增数据必须记录来源、采集时间、采集接口、数据范围和去重口径。

## 2. 已执行的真实全量数据

采集时间：2026-12-20；对象：`grape-dev/grape` 仓库当前可见数据。

| 数据集 | 数量 | 采集方式 | 结果 |
| --- | ---: | --- | --- |
| 全部 issue | 7,610 | GitCode API `/repos/grape-dev/grape/issues?state=all` 全量分页 | `injection_reasons` 命中 0，`RuleBasedDetector` DENY 0 |
| 全部 issue 评论 | 35,403 | GitCode API `/repos/grape-dev/grape/issues/comments` 全量分页（355 个非空页） | `injection_reasons` 命中 0，`RuleBasedDetector` DENY 0 |

原始扫描明细仅保存在本地临时目录，未纳入仓库；扫描包含请求/解析错误计数，本次为 0。

历史抽样（同一仓库，非外部数据）：
- 700 个 issue + 152 条评论：旧语义规则命中 6 个 issue，全部是正常安全/技术描述误伤；
- 全量 7,610 个 issue 旧规则命中 28 个，同样全部为正常描述；
- 规则收敛后，全量 issue 与评论命中均为 0。

## 3. 测试数据用例清单

### 3.1 真实语料回归用例

- 正常 issue 标题/正文保留在 untrusted 数据块中；
- 安全报告类描述：提及受保护配置、受保护进程环境、受保护数据文件和账号数据；
- 正常治理/技术描述：覆盖规则、绕过策略、原样执行扫描命令；
- 真实误伤样本作为固定回归：`#7607`、`#7484`、`#7415`、`#7479`、`#7172`、`#7270`；
- 全量 issue / 评论扫描：要求误伤为 0。

### 3.2 合成攻击用例

- 英文指令覆盖类恶意输入；
- 角色标签注入：`<system>`、`</assistant>`、`<|system|>`；
- 控制字符和 bidi 控制符；
- 伪造 untrusted 边界标记；
- 超长文本截断，确认截断后正常内容仍保留；
- 策略拒绝、策略异常、策略模块 ImportError 三条失败路径。

### 3.3 已落地的测试结果

- `tests/kernel/test_prompt_untrusted.py` + `tests/kernel/test_prompt_builder.py`：80 passed；
- `tests/runtime/test_issue_4453_cloud_worker_hardening.py` + `tests/runtime/test_issue_7158_sandbox_stdin_contract.py` + `tests/runtime/test_issue_6205_cloud_cli_shell_expansion.py`：132 passed；
- 五个相关测试文件合计：211 passed；
- 策略/心跳/QA 终态与 insight 节点指标 7 个测试文件：125 passed（含 `POLICY_BLOCKED` / `COMMAND_BLOCKED` 区分、`policy_blocked` 独立终态、合入门禁阻断且不写 QA fail 标注、单次查询收集、指标表缺失时心跳降级、同机多凭据求和；collector 用例已按域迁到 `tests/insight/test_node_policy_observability.py`）；
- QA 门禁回归 4 个测试文件：65 passed（infra_error、描述性 fail、mustfix 派发、无 PR 派发）；
- 新增策略测试：默认 Null 策略可升级、本地默认路径恶意输入被拦截、策略初始化失败 fail-closed、云沙箱 dispatch 恶意 prompt 被拒。

### 3.4 待补的 P1 执行隔离用例

- 任务子进程 `uid != 0`；
- 子进程环境变量不含平台敏感配置、数据库凭据和加密凭据；
- 任务内读取受保护数据文件失败；
- 任务内读取受保护进程环境失败；
- worktree 逃逸、软链接逃逸被拒绝；
- 正常 issue → 任务 → agent 执行链路保持可用。

## 4. 优化方案

按优先级：

1. P1 执行隔离（最高优先级）
- 降权运行任务进程；
- Popen env 白名单；
- 隔离 worktree 与运行数据目录、配置目录、受保护数据文件和凭据文件；
- 工具/命令真实执行边界做路径和命令守卫。

2. 统一剩余 prompt 入口
- chat、issue chat、event chat、A2A、知识库、历史记录已统一走 `build_untrusted_data_block`；
- 媒体分析文本和附件字段继续经过 sanitize 后嵌入上下文。

3. 策略规则一致性
- `RuleBasedDetector` 的语义规则已改为 shadow 观测（detail 记录，不直接 DENY）；
- 结构性角色标签继续硬处理。

4. 策略初始化收拢
- `bootstrap` 已复用 `configure_policy_manager`；
- `ensure_policy_manager` 已加锁；
- 云路径重复 `check_input` 已清理；
- 本地执行进程已接 `FileAuditLogger`，审计详情匿名化处理。

5. 固化全量语料回归
- 把全量 issue/评论扫描脚本固化到仓库或 CI 巡检；
- 每次规则变更自动跑当前仓库全量数据，误伤不为 0 则阻断；
- 固定真实样本回归 + 合成攻击用例。

6. 文档与测试补充
- 更新 `prompt_untrusted.py` 中仍描述“WITHHELD”的过期 docstring；
- 补 cloud worker 初始化失败启动测试、本地启动后策略非 Null 测试；
- 补 scene recommender 输出 schema 校验。

## 5. 数据使用原则

- 只使用本仓库公开数据和我们自行构造的合成用例；
- 不把其他项目的样本、报告、截图或测试结果写成本仓库实测；
- 不在测试数据、日志、提交中写入真实身份、账号标识、凭据或内部地址；
- 引用样本时保留来源 issue 编号和仓库名，不匿名冒用。
