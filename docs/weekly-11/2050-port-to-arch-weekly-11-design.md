# #2050 移植到 arch-weekly-11 方案（含「场景推导只告警不派发」护栏）

状态：待批准 · 目标分支 arch-weekly-11 · 源改动 weekly-mys（#2050 三提交 + 护栏 5404b65de）

## 1. 结论先行

**单 cherry-pick 不成立，必须手工移植。** 实测（worktree detach 到 arch-weekly-11 后
`git cherry-pick 5404b65de`）三个冲突：

```
CONFLICT (modify/delete): tests/test_issue_2050_structured_handoff_stall.py
CONFLICT (content): src/api/patrol_compensate.py
CONFLICT (content): src/api/patrol.py
```

原因是 arch-weekly-11 **整批 #2050 都不存在**（不只我这层护栏）：

| 符号 / 文件 | weekly-mys | arch-weekly-11 |
|---|---|---|
| `resolve_handoff_target` / `derive_next_target_from_scene` / `structured_handoff_exists` / `has_newer_issue_event` / `issue_stage_value` / `extract_legacy_text_handoff` | 有 | 全无 |
| `src/api/pipeline_constants.py`（37 行） | 有 | 无 |
| `TARGET_SOURCE_*` / `HANDOFF_RESULT_*` / `STALL_STATE_*` 常量 | 有 | 全无 |
| `pipeline_status.compute_stall_state` / `attach_stall_state` | 有 | 无（文件存在，322 行 vs 436 行） |
| `contracts/a2a_handoff*.schema.json` | 有 | 无 |
| A2A 端点里的 `handoff_result` 分类 / `source_event_seq` 字段 | 有 | 无（`_a2a_source_event_seq` 是 #476 的旧物，只做反查） |
| `tests/patrol_fakes.py` / `test_issue_2050_...py` | 有 | 无 |

两线已分叉：arch 独有 4920 提交、weekly-mys 独有 84 提交；更关键的是**目录结构分家**——
arch 把路由搬到了 `src/domains/*/routes/`（a2a 端点在
`src/domains/runtime/routes/webhook.py:1125`），weekly-mys 还在 `src/api/routes/webhook.py`。

## 2. 目标与非目标

目标（本 MR 范围内）
- arch 上具备与 weekly-mys 等价的 #2050 能力：结构化 handoff 主证据、停滞兜底判据、
  `stall_state` 可见性。
- 护栏一并带上：**场景序推导只作告警建议，绝不进入自动派发**（不存在「先自动派、再补护栏」的窗口）。

非目标
- #2126（托管诊断/一键修复）不在本批：arch 上同样缺 `host-status.js` 等，属另一条独立需求。
- 不改 arch 既有 a2a 门禁语义（#1667 队列 / #1770 guard / #1962 时间窗）。

## 3. 移植块（按依赖顺序）

| 块 | 内容 | 源（weekly-mys） | arch 落地目标 | 行数 | 做法 |
|---|---|---|---|---|---|
| P1 | 共享常量单源 | `src/api/pipeline_constants.py` 新增 | 同路径新增 | 37 | 直接新增文件，无依赖 |
| P2 | 停滞态计算 | `src/api/pipeline_status.py` +114 | 同路径，插到文件尾 | 114 | 纯函数，无 arch 依赖；`enrich_pipeline_business_status` 尾部 +2 行挂载 |
| P3 | 判据函数 | `patrol.py` +254/-11 | 同路径（arch 1070 行 vs mys 1363） | 254 | 按函数整段插入：`extract_legacy_text_handoff` / `issue_stage_value` / `has_newer_issue_event` / `structured_handoff_exists` / `derive_next_target_from_scene` / `resolve_handoff_target`；`detect_broken_chains` 内层逻辑手工改写（arch 版少两级分页与 S31 known 集细节，**须逐谓词对齐**） |
| P4 | 补偿器口径 + 护栏 | `patrol_compensate.py` +31/-3 与 5404b65de +11 | 同路径（arch 549 行） | 42 | `RecheckHandler.handle` 内替换 `extract_next_step` 直解为 `resolve_handoff_target`，随后加护栏分支（`TARGET_SOURCE_PIPELINE` → needs_human / `pipeline_target_advisory`） |
| P5 | A2A 端点契约 | `routes/webhook.py` +76/-21 | **`src/domains/runtime/routes/webhook.py`**（需改写导入/上下文） | 97 | 加 `source_event_seq` 字段、`_handoff_result_of`、`_augment_a2a_dispatch_response`；arch 端点签名与 body 类一致（`A2AHandoffBody` 已存在）但 `queue/force` 描述字段是老版本，不动 |
| P6 | 前端可见性 | `index.html` 3/3、`pipeline.js` 16/3、`issues.js` 7、i18n zh/en 10 | arch 同路径（`src/api/static/...`） | 36 | arch 无 `host-status.js`（#2126 的东西），不引用；index.html 的 JS 版本号与 i18n 版本号按 arch 现值递增 |
| P7 | 契约 + 文档 | `contracts/*.schema.json` 47、`docs/openapi|help/api/12-a2a.md` 14 | 同路径 | 61 | 直接新增/追加 |
| P8 | 测试 | `tests/patrol_fakes.py` 69、`test_issue_2050_...py` 350、`test_patrol_unit.py` -7/+63 | arch 测试按域分目录：落 `tests/mgmt/`（arch 已有 `tests/mgmt/test_patrol_unit.py`） | 419 | `patrol_fakes.py` 新增；新用例整文件搬；`test_patrol_unit.py` 里被搬走的 fakes 部分按 arch 版现状裁剪（arch 该文件与 mys 不同源，须逐段核对） |

合计：**生产代码约 590 行**（P1–P7，含护栏 11 行）、**测试约 420 行**、文档/契约 108 行。

## 4. MR 策略

建议**单个 MR**（arch 侧一次成型），内部按 P1→P8 分 8 个提交，便于逐块 review 与定位：

1. `feat(#2050): add shared pipeline constants`
2. `feat(#2050): add stall state computation`
3. `feat(#2050): structured handoff and stall detection judges`
4. `fix(#2050): recheck resolves target via structured contract; scene-order derivation stays advisory`
5. `feat(#2050): a2a handoff response classification`
6. `feat(#2050): surface stall state in pipeline and issue views`
7. `docs(#2050): contracts and api docs`
8. `test(#2050): structured handoff and advisory guard coverage`

拆成两个 MR（内核 P1–P5 / 前端 P6）只有在希望前端评审独立时才值得，代价是前端那半必须等内核合入。

## 5. 验收

- arch 工作树内跑：新增用例全绿 + `tests/mgmt/test_patrol_unit.py`、`tests/runtime/test_a2a_queue.py`、
  `tests/runtime/test_a2a_redo.py`、`tests/runtime/test_a2a_dedup_queue_1667.py`、
  `tests/runtime/test_issue_1770_a2a_dispatch_guard.py`、`tests/runtime/test_issue_1962_a2a_time_window.py`
  回归无新增红。
- mock 驱动的功能验证：`scripts/mock_2050_advisory_verify.py` 指向 arch worktree 复跑，
  14 项应全 PASS（尤其「推导命中派发零次」与「文本已声明目标仍可补发」）。
- 性能：复用同脚本的阶梯基准，arch 上重测每候选 SQL 数与整轮耗时；口径与 weekly-mys 对齐（约 9 SQL/候选）。
- 架构守护门禁：前端文件改动须 bump `index.html` 的 JS 版本号与 `__I18N_CACHE_VER__`（arch 现值以 arch 为准）。

## 6. 风险与回滚

| 风险 | 说明 | 处置 |
|---|---|---|
| `detect_broken_chains` 两线实现不同源 | arch 版少了部分分页/known 集细节，逐谓词搬易漏 | P3 单独评审；用例覆盖五条路径（结构化命中 / 文本命中 / 推导 / 终态 / 暂停） |
| 端点位置分家 | `src/api/routes/webhook.py` → `src/domains/runtime/routes/webhook.py` | P5 独立提交，先跑 `tests/contracts/test_a2a_contract_split.py` 与 a2a 组回归 |
| 常量重复定义 | arch 可能把终态/暂停集合散落在多处 | P1 落地后 `grep` 全仓对齐，重复处改为 import，不做静默覆盖 |
| 增量上线观感变化 | arch 上停滞 finding 是新增告警源 | finding 走既有 `grape_t_patrol_findings` 通道；补偿开关 `patrol:compensate_enabled` 可即时关；护栏分支本身不派发，风险最小 |
| 双线并行漂移 | arch 与 weekly-mys 同时演进同一文件 | 移植后两线各自为营；后续若要收敛，以 arch 为结构权威 |

## 7. 待批准后的执行顺序

1. 从 `gitcode/arch-weekly-11` 拉 `feat/2050-on-arch-weekly-11` 分支（worktree 隔离，不动 `~/grape-oss` 工作区）。
2. 按 P1→P8 落块，每块跑相关测试，全部通过后一次性 push 建 MR。
3. MR 描述只用英文（仓库规范），正文列 8 个提交与验收证据；不关联 issue 编号以外的引用。