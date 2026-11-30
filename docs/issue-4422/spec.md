# Issue #4422 需求文档（Spec）

## 背景

`GET /api/runtime/tasks/{task_id}/env`（runtime.py `runtime_task_env`）此前只做
`_require_credential`（合法 rta_ 凭据即过），未校验凭据与目标任务/引擎/owner 的
任何归属关系。任意注册账号的 worker 凭据可枚举他人 task_id 读取其任务 env
（云 AK/SK + #990 会话令牌 + #1745/i7 LLM 凭据），构成 IDOR（BOLA）。

## 目标（A 档止血）

env 返回前强制校验调用凭据与目标任务归属关系，不匹配即 404 且响应体不含任何
env 键；同口径 worker 端点（按 task_id 取数）做同口径清点与对齐。

## 范围

In：env 归属校验；runtime 域 task-access 共享校验函数；同口径端点清点+修复；
拒绝分支日志 + `grape_runtime_task_access_denied_total{reason}` 指标；四分支单测
（跨账号/跨 runtime/任务不存在/凭据失效）+ 正常路径回归。
[第5轮追加] 全局级凭据新发通道收口：普通用户 scope=global → 403（管理台专属，
token_type='admin' 身份发放，能力限定 global-only）；存量 global 凭据可用性不变；
拒绝路径惰性计数 `grape_settings_global_cred_denied_total`。

Out（另立单）：B 任务级短时令牌；C 敏感值执行期兑换；存量已泄露凭据轮换；
前端改动；env 内容变更；recover-orphans 等 runtime_id 维度写型端点的归属校验
（[PR #2326 审查修复 Spec-2] 已在 plan.md 同口径清点显式登记，B 档另立单）。

## 判定顺序（fail-closed）

1) 任务不存在 → 404（与不存在同形，不泄露存在性）；
2) `agent_runtimes.credential_id == 调用凭据 id` → 放行（runtime 锚）；
3) 凭据 scope=user 且任务 owner 与凭据 owner 同账号 → 放行（同账号多设备）；
4) runtime.credential_id 为空（历史数据：本机直连引擎 credential_id=0 或
   历史空值行）→ owner 退化校验（不限 scope，legacy 行唯一剩余归属锚是
   owner，且 register upsert 键为 (credential_id, name) 不会回填自愈），
   同账号放行计 `legacy_runtime` 指标（供回填清点），跨账号拒绝；
   [PR #2326 审查修复 Spec-3]
5) 其余 → 404，reason=cross_account|cross_runtime。

## 验收标准

1) 跨账号读 env → 404 且响应无任何 env 键；2) 正常路径 200 字段与现状一致；
3) 同账号多设备放行、跨账号拒绝；4) 跨 runtime 按设计拒绝；5) 单测覆盖四分支；
6) 拒绝分支有日志与计数指标；7) 同口径端点清点结论写入 MR；8) 全量现有测试通过。
