# Plan: Issue #7112 — 编码工作区 pre-push 依赖探测与可降级门禁

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 探测与执行顺序 | 先探测，但**不**按探测结果跳过本地钩子；本地钩子照常执行，失败后才用探测事实归因 | 平台无从知道某个仓库的钩子是否真用得到这三类依赖：按探测先跳过，会让「不用 DB、机器上也没 pnpm」的仓库无差别丢掉 lint/类型/单测（改动前它们本来通过）。先跑后归因既保住 AC1「依赖齐全行为不变」，又保住 AC2「缺失不阻塞」 |
| 缺失的处理 | 子项降级（`skipped_env_missing`），不放宽真实失败 | 只有「环境不可用」让路，保留门禁对代码质量的约束；`--no-verify` 这类整体绕过不在考虑内 |
| 降级开关 | 显式严格模式 `GRAPE_PRE_PUSH_ENV_STRICT=1` | CI/维护者需要完整门禁语义，避免降级被当成日常推送方式 |
| 探测落点 | 独立探测函数 `dependency_check.probe_pre_push_dependencies`，返回 `(ok, missing[], repair_hint)` | 与既有工作区前置检查同模块同范式，便于单测与复用；诊断文案单一产出口，装配点不自行拼文案 |
| 凭据判定 | PG 不可达时只报 `postgres_missing`；可达且无凭据才报 `db_credential_missing` | 服务都没起时无法区分「没凭据」与「没库」，只报能确定的结论，避免误报 |
| 轻量依赖 | 只复用工作区已在跑的 PostgreSQL（`host:port` 探测），不做服务编排 | 本仓没有本地服务编排能力（Out of Scope），探测复用即「工作区既有本地服务能力」 |
| 降级事实回写 | 结构化日志行 + `agent_tasks.errors` 诊断槽（`error_code=env_degrade`） | 后台按 reason 枚举聚合；诊断槽沿用交付降级诊断同一写通道，任务上下文带着「这次推送靠降级过的」跑下去 |

## 改动

- `src/domains/runtime/engine/dependency_check.py`：新增
  `probe_pre_push_dependencies`（pnpm / PostgreSQL / 数据库凭据，注入点 `which`/`run`/`tcp`）、
  `pre_push_degrade_report`（诊断文案单一产出口）、`record_env_degrade`（日志 + 诊断槽，
  best-effort）、`pre_push_env_strict`（严格模式开关）。
- `src/domains/runtime/engine/branch_guard.py`：钩子模板新增 shell 层门禁分支
  （`--probe` → `--env-degrade`），两个子模式由 `pre_push_env_probe_main` /
  `pre_push_env_degrade_main` 实现；内联解释器代码抽成 `GUARD_CODE` 供三条调用共用；
  `HOOK_TEMPLATE_VERSION` 递增到 `2028-12`（模板语义变化必须递增，否则存量 worktree
  永不升级）。
- `.env.example`：登记严格模式开关与探测超时。
- `docs/issue-7112/`：本 spec/plan/task。

## 取舍

- 门禁子模式内部异常一律静默 exit 0（不输出结论词）：shell 因此回落到「本地钩子失败即
  硬失败」，探测故障永远不改变失败语义，也不会把真实失败降级放行。
- 严格模式阻断发生在本地钩子之后、分支守卫之前：诊断可见，且不写 env_degrade 记录。
- 本地钩子的失败输出原样留在 stderr：降级诊断补「为什么判成环境问题」，不吞原始输出。
- 下游 qa 审查/CI 兜底本次未跑成的本地检查（Spec 风险表中的 High 项缓解）。