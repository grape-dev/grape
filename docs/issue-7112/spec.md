# Spec: Issue #7112 — 编码工作区 pre-push 依赖探测与可降级门禁

## 目标

coding 工作区的 pre-push 会执行目标仓库自带的钩子（安装时保留为 `pre-push.grape-local`，
如 `pnpm verify:fast`），它依赖本机 pnpm / PostgreSQL / 数据库凭据。工作区未预置这些依赖
时钩子必然失败，门禁按硬失败拦掉整条 `grape git push`，Agent 无法推送交付
（后台反馈 42954 / 42991 / 42999 聚合）。

本 Issue 让「环境不可用」与「代码/测试失败」两类结果分流：前者输出可定位诊断并降级放行，
后者维持硬失败语义；降级事实回写 env_degrade 供后台聚合。

## 范围

- 探测：pnpm（可执行 + `--version`）、PostgreSQL（`host:port` 可达）、数据库凭据
  （URL 形态或 `PGUSER`+`PGPASSWORD`）。
- 门禁分流：本地钩子失败后按探测事实归因；环境缺失 → `skipped_env_missing` 降级放行、
  输出「缺什么 / 怎么补 / 降级后失去什么」，回写 env_degrade；依赖齐全 → 原样硬失败。
- 严格模式开关：`GRAPE_PRE_PUSH_ENV_STRICT=1` 恢复「依赖缺失即硬失败」。
- 不动：目标仓库自身的 pre-push 脚本与业务测试内容；数据库容器编排（只复用工作区已在跑的
  实例）；Windows `python3` 桩/钩子解析类问题（#6938/#6541）。

## 验收

1. 依赖齐全时门禁行为与改动前一致（本地钩子通过仍通过、失败仍硬失败）。
2. 缺 pnpm / 缺 PostgreSQL / 缺数据库凭据三类场景不再硬性阻塞推送，诊断含缺失项 + 补齐
   方式 + 降级影响，并记 `skipped_env_missing`。
3. 代码或测试本身失败（依赖齐全）仍硬失败，不被降级放过。
4. 严格模式下三类缺失场景恢复硬失败语义。
5. 新增回归覆盖三类缺失与依赖齐全场景；现有测试通过。