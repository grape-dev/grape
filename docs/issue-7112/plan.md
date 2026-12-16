# Plan: Issue #7112 — 编码工作区 pre-push 依赖探测与可降级门禁

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 探测与执行顺序 | 先探测，但**不**按探测结果跳过本地钩子；本地钩子照常执行，失败后才用探测事实归因 | 平台无从知道某个仓库的钩子是否真用得到这三类依赖：按探测先跳过，会让「不用 DB、机器上也没 pnpm」的仓库无差别丢掉 lint/类型/单测（改动前它们本来通过）。先跑后归因既保住 AC1「依赖齐全行为不变」，又保住 AC2「缺失不阻塞」 |
| 缺失的处理 | 子项降级（`skipped_env_missing`），不放宽真实失败 | 只有「环境不可用」让路，保留门禁对代码质量的约束；`--no-verify` 这类整体绕过不在考虑内 |
| 降级开关 | 显式严格模式 `GRAPE_PRE_PUSH_ENV_STRICT=1` 恢复硬失败；显式确认 `GRAPE_PRE_PUSH_ENV_DEGRADE=1` 在证据不足时人工强制降级 | CI/维护者需要完整门禁语义；失败输出无法佐证、但人工确认确由环境缺失引起时，仍需一个显式通道，而不是放宽判据 |
| 降级判据 | 必须先有失败侧一手证据：本地钩子退出码 126/127，或钩子输出命中**缺失项自己的服务/命令标识**（`pnpm: not found`、`psql: could not connect`、`password authentication failed` 等）；无证据保持硬失败 | 旁路探测只能说明环境缺什么，不能证明本次失败由它引起；泛词（`database`/`connection refused`/`password`）任何失败都可能带上，据此降级会把真实 lint/单测失败误放行（QA F1） |
| 探测落点 | 独立探测函数 `dependency_check.probe_pre_push_dependencies`，返回 `(ok, missing[], repair_hint)` | 与既有工作区前置检查同模块同范式，便于单测与复用；诊断文案单一产出口，装配点不自行拼文案 |
| 凭据判定 | PG 不可达时只报 `postgres_missing`；可达且无凭据才报 `db_credential_missing` | 服务都没起时无法区分「没凭据」与「没库」，只报能确定的结论，避免误报 |
| 轻量依赖 | 只复用工作区已在跑的 PostgreSQL（`host:port` 探测），不做服务编排 | 本仓没有本地服务编排能力（Out of Scope），探测复用即「工作区既有本地服务能力」 |
| 降级事实回写 | stderr 诊断行 + `agent_tasks.errors` 诊断槽（`error_code=env_degrade`，含 `hook_exit_code` 与钩子输出尾部）；写失败升级为固定 marker `env_degrade_write_failed task=… reason=…`，且先落库后打印，诊断的记录状态取自已落库结果 | 诊断槽沿用交付降级诊断同一写通道，任务上下文带着「这次推送靠降级过的」跑下去；日志行供 stderr/后台按 reason 枚举聚合（聚合读取方不在本仓，见下「取舍」）；先落库再打印保证文案与真实结果一致；未取得 `GRAPE_TASK_ID` 时诊断只说「未写入任务诊断槽」，不冒充已写入（QA F2） |

## 改动

- `src/domains/runtime/engine/dependency_check.py`：新增
  `probe_pre_push_dependencies`（pnpm / PostgreSQL / 数据库凭据，注入点 `which`/`run`/`tcp`）、
  `pre_push_degrade_report`（诊断文案单一产出口）、`pre_push_degrade_corroborated`
  （失败侧证据判定）、`record_env_degrade`（stderr 日志行 + 诊断槽，写失败 marker，
  best-effort）、`pre_push_env_strict` / `pre_push_env_force_degrade`（严格/显式确认开关）。
- `src/domains/runtime/engine/branch_guard.py`：钩子模板新增 shell 层门禁分支
  （`--probe` → `--env-degrade`），两个子模式由 `pre_push_env_probe_main` /
  `pre_push_env_degrade_main` 实现；内联解释器代码抽成 `GUARD_CODE` 供三条调用共用；
  `HOOK_TEMPLATE_VERSION` 递增到 `2028-13`（模板语义变化必须递增，否则存量 worktree
  永不升级）。
- `.env.example`：登记严格模式开关与探测超时。
- `docs/issue-7112/`：本 spec/plan/task。

## 取舍

- 门禁子模式内部异常一律静默 exit 0（不输出结论词）：shell 因此回落到「本地钩子失败即
  硬失败」，探测故障永远不改变失败语义，也不会把真实失败降级放行。
- 严格模式阻断发生在本地钩子之后、分支守卫之前：诊断可见，且不写 env_degrade 记录。
- 本地钩子的失败输出原样留在 stderr：降级诊断补「为什么判成环境问题」，不吞原始输出。
- 降级事实当前只在任务诊断槽与 stderr 日志行可见，本仓无 `env_degrade` 聚合读取方；
  「后台按 reason 聚合」需另行接入消费方，本 PR 不新增读取路径（QA F5）。
- 下游 qa 审查/CI 兜底本次未跑成的本地检查（Spec 风险表中的 High 项缓解）。