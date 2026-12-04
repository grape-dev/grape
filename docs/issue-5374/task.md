# Issue #5374 任务拆解（Task）

| # | 任务 | 产出 | 状态 |
|---|---|---|---|
| T1 | `repo_manager.py` 新增 `resolve_webhook_reuse` + `WEBHOOK_REUSE_*` 常量（决策表唯一实现） | 代码 | ✅ |
| T2 | `_setup_kwargs_fn` 第三参统一为 `owner_webhook` 语义 | 代码 | ✅ |
| T3 | `setup_github_webhook` 删除 token 缺省：缺 secret 生成随机密钥 + 回写库（回读确认），写失败删 hook 并 loud fail（S2） | 代码 | ✅ |
| T4 | `repos.py` 四入口改调 helper（通用 host / create_new_repo / GitHub 专线 / repair_host） | 代码 | ✅ |
| T5 | 删旧失败结构化失败（`webhook_mismatch`），不写 secret / 不写 token | 代码 | ✅ |
| T6 | `mgmt_local.get_repo_webhook_config` 读优先级 + `webhook_secret_source`（S3） | 代码 | ✅ |
| T7 | `webhook_alignment.py`：存量对齐 / 对账（15min、1h 冷却）/ GitHub ping 校验（S4） | 代码 | ✅ |
| T7b | 生产接线：`start_webhook_alignment_scheduler()` 由 `server_tasks.start_mgmt_tasks` 单点登记（`stop_mgmt_tasks` 同组关闭）；token resolver 增 `host_user_id` 用户令牌级 | 代码 | ✅ |
| T8 | `repair_host` reuse 后 ping 校验，失败重建一次仍失败 loud fail（S4） | 代码 | ✅ |
| T9 | 新增 `tests/mgmt/test_issue_5374_webhook_secret_alignment.py`（决策表 / 优先级矩阵 / ping / 无 secret 抛错 / 连续 3 次托管 secret 不变） | 测试 | ✅ |
| T10 | 源级守卫随实现迁移（`tests/runtime/test_issue_372_round2_audit.py`） | 测试 | ✅ |
| T11 | 回归：`tests/mgmt` webhook 用例 + `tests/runtime/test_issue_372_round2_audit.py` | 验证 | ✅ |
| T12 | 自审查（5 轴 + 开源前置增量检查）→ 提 PR（base `arch-weekly-11-yaw`）→ 评论 → A2A QA | 交付 | ⏳ |
| T13 | 对齐令牌候选链（托管人 → 平台列 → rc webhook → bot）与多候选重试（S6） | 代码 | ✅ |
| T14 | path A 残留 secret 清理阶段 `clear_path_a_stale_secrets`（S7） | 代码 | ✅ |
| T15 | 读路径双读分歧日志（只记来源）（S7） | 代码 | ✅ |
| T16 | 全局换发按方言取密钥并落库 `_swap_webhook_secret`（S8） | 代码 | ✅ |
| T17 | 复用自愈 `ensure_github_hook_consistent`（ping → 重建一次 → loud fail）（S9） | 代码 | ✅ |
| T18 | `resolve_webhook_reuse` 支持 `remove_args_provider` 惰性求值（S9） | 代码 | ✅ |
| T19 | owner 模式重建失败保留 `webhook_id`（S9） | 代码 | ✅ |
| T20 | 新增 `tests/mgmt/test_issue_5374_scenarios.py`（S1–S8）+ 回归基线对照 | 测试 | ✅ |
| T21 | 同步 dev 基线 `b26ff1f9a4`，MR 改投 `dev`（#2919） | 交付 | ✅ |
| T22 | A11：拒绝台账读下沉 insight 域并经 public 转发，读失败可见 | 代码 | ✅ |
| T23 | C3：align/rebuild/stale_clear 审计留痕（insight.track.audit） | 代码 | ✅ |
| T24 | A13：对齐/对账结果指标（kernel.webhook_metrics.record_alignment） | 代码 | ✅ |
| T25 | CS3-08：ping 三态（ok/mismatch/unavailable），不可用不重建 | 代码 | ✅ |
| T26 | CS1-14/17 + CS4-02/22 + CS2-04：重建原语归一、删死代码、日志限频、冷却淘汰、变量改名 | 代码 | ✅ |
| T27 | 场景 S9/S10 + 回归基线复跑（lint/arch/审计断言） | 测试 | ✅ |
| T28 | ping 只认本次 ping 事件（历史 2xx 不判健康）+ `WEBHOOK_REUSE_REUSE` 导入修复 | 代码 | ✅ |
| T29 | 路由级行为覆盖确认：`test_github_webhook_owner_token.py` 38 passed（复用分支不写令牌列） | 验证 | ✅ |
| T30 | A13 指标真正注册（install 增建 alignment Counter；S11 断言 collect） | 代码 | ✅ |
| T31 | C2：ping/deliveries 成功路径日志（attempt/条数/状态码，无密钥） | 代码 | ✅ |
| T32 | N2：DELETE 404 幂等（已删 hook 不再卡 pending）；S12 | 代码 | ✅ |
| T33 | F4：对账重建与对齐共用候选重试 `build_repo_webhook_with_candidates`；S13 | 代码 | ✅ |
| T34 | N4：`repair_host` 两处判据改三态 probe（只 mismatch 重建）；S14 | 代码 | ✅ |
| T35 | A7：扫描改分页短锁（fetchone），`check_async_blocking` 相对 dev 零增量 | 代码 | ✅ |
| T36 | CS3-08：对齐筛选纳入 `webhook_pending` 行（hook_id 已清 0 也能重试） | 代码 | ✅ |
| T37 | N3/F2：rc webhook 候选解密后再当令牌 + 用例 | 代码 | ✅ |
| T38 | A8：跨域锁走 `runtime.public.distributed_lock`；repair 收敛三原语；删死代码 | 代码 | ✅ |
| T39 | R1：T28 的口径真正落地——ping 判定按 `delivered_at` 只认本次探测的最新一条投递（改前取「任意一条 2xx」，历史 ping 会判假健康） | 代码 | ✅ |
| T40 | R2：验签读路径平台列 `_decrypt_repo_secret`（明文兼容、解不开回落 rc） | 代码 | ✅ |
| T41 | R3：五处 `clear_managed_repo_webhook_secret` 检查返回值，失败 loud fail | 代码 | ✅ |
| T42 | S1：删除 `verify_github_webhook_ping` 布尔兼容层；用例改用三态 probe | 代码 | ✅ |
| T43 | S2：`_hook_missing_error` 只认结构化 404（文本匹配降级为线索） | 代码 | ✅ |