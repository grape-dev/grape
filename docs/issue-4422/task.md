# Issue #4422 任务拆解（Task）

1) [x] 共享校验模块 `src/domains/runtime/task_access.py`
   （ensure_task_access 双锚判定 + 拒绝日志 + denied/legacy 指标惰性安装）
2. [x] 红测试 `tests/runtime/test_issue_4422_task_env_access.py`
   （四拒绝分支 / 三放行分支 / 同口径端点 / 可观测性；历轮扩至 33 用例，
   含 A3 锁形态守卫 2 / M6 legacy 分态 2 / global 收口 2 / N1 组织上下文 3）
3. [x] env 主目标接入（runtime_task_env 组装前 fail-closed）
4. [x] 同口径端点接入：start / progress(+v2) / messages / usage /
   complete(+v2) / fail(+v2) / requeue / skill-zip / state（保留 not_found 语义）
5. [x] 全量回归：新用例 18/18 通过；runtime 域既有测试回归
6. [x] [架构守护历轮整改] A3 锁外读（read_cursor_for）/ M6 legacy 计数分态 /
   M4+I16 测试隔离 / M5 rebase 基线对齐 / global 收口（普通用户 403、admin 通道
   global-only + admin: 前缀 + 拒绝计数 + C3 发放审计 runtime_credential_issued）/
   N1 require_org_member_or_admin 组织上下文恢复。
7. [x] [PR #2326 审查修复回填（S1+Spec-1/2/3+S5/S6/S7）]
   - S1：指标名补 `grape_` 前缀（grape_runtime_task_access_denied_total /
     grape_runtime_task_access_legacy_runtime_total），测试断言同步；
   - Spec-1：v2 端点 complete-v2/fail-v2/progress-v2 先 ensure_task_access
     再 _validate_task_engine_uid，消除 403 TASK_ENGINE_UID_MISMATCH 泄露面；
   - Spec-2：plan.md 同口径清点显式登记 recover-orphans（runtime_id 维度
     写型 BOLA，另立单跟踪 B 档）；
   - Spec-3：规则 4 owner 退化不限 scope（legacy 行不回填自愈，收窄即
     global/repo scope legacy 任务全线 404），plan.md 表述同步修正；
   - S5：未知 reason 改 fail-loud（不再静默改记 cross_runtime）；
   - S6：_counters() 死返回值移除（改 _ensure_install()）；
   - S7：运行期死断言移除（_deny 标注 NoReturn 完成类型收窄）；
   - 新用例补 7 个（25 总数）：v2 归属先行 3 + 规则 4 跨 scope 3 + 指标名 1。
7. [ ] MR 提交（含同口径清点结论）→ QA 审查 → 复审回 QA
