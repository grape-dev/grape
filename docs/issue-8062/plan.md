# Issue #8062 — 方案设计与任务拆解

## 方案
1. `src/domains/runtime/engine/engine_select.py`：`engine_detach_after_seconds()` 用 `env_int` 动态读取 `ENGINE_DETACH_AFTER_SECONDS`（0 禁用），新增 `engine_archive_policy()` 输出启用状态/阈值/建议阈值（移除无消费者的保留期字段）；`_detach_dead_engine_bindings` 按动态阈值执行软归档。
2. `src/domains/runtime/routes/runtime.py`：注册与心跳写 online 时清空 `detached_from_scenes_at`，恢复归档引擎。
3. `src/domains/runtime/public/__init__.py` + `src/domains/runtime/credential_merge.py`：runtime 查询补 `detached_from_scenes_at` / `runtime_info`；`ensure_device_credential`/`register_device_credential_any` 复用同设备 active global 凭据，非 active 状态保持 disabled/revoked 不变；`merge_duplicate_worker_credentials(dry_run)` 的扫描/合并/审计编排独立在 `credential_merge.py`：只捕获预期 DB 异常，user scope owner 无法确认时跳过该组（fail-closed），合并前校验 provider/sandbox/install 引用与 runtime 唯一键可完整重指向，不可重指向即中止整批（事务回滚），repo 关联重指向 keeper；`admin_purge_terminal_sandboxes` 清理审计附 provider 分组计数与代表样本；新增 `engine_archive_policy` 导出。运维调用方式：在受控 Python 环境 `python -c "from src.domains.runtime.public import merge_duplicate_worker_credentials as m; print(m(dry_run=True))"` 先 dry-run，再以 `dry_run=False` 执行。
4. `src/domains/mgmt/routes/settings.py` + `src/domains/mgmt/runtime_dedupe.py`：设备/引擎去重、设备归并、归档策略独立在 `runtime_dedupe.py`；设备/引擎出口统一去重键（归一化设备名 + 归一化引擎名 + 归一化 runtime_info），保留主行并附 `sources` 与 `dedupe_scope=display_only`/`display_only=true`（展示层合并，不迁移 scene.nodes/任务/凭据引用），接口顶层同标 `dedupe_scope`；默认过滤归档行与 disabled 凭据 runtime，`include_archived` 可选查看；两条读接口响应补 `archive_policy`；模板列表补充 `bound_engines` 摘要（仅匹配模板所属 provider 关联凭据且调用方可见的引擎，来源设备/凭据、effective、template_probe_status/state），SQL 读取与 runtime 聚合拆分 helper。
4b. `src/domains/runtime/engine/archive_guard.py` + `soft_archive_zombie_runtime`：软归档前以单一引用判官校验 scene 绑定（id/uid 双轨）、启用中的自动化任务（id/uid 双轨）与未完成 agent_tasks（状态词表派生自 `src.kernel.task_states`）引用；被引用、JSON 解析失败或引用查询失败时跳过归档（fail-closed）。`_detach_dead_engine_bindings` 在锁外一次性预取引用索引并在锁内复用，agent_tasks 引用一次批量查询，循环内仅按 runtime 读取自身行。
5. `src/domains/mgmt/sandbox_template_model.py`：`apply_template_model` 输出 `bound_engines`，`engine_count` 与清单一致。
6. 前端：`TemplatePanel.vue` 展示绑定引擎清单/计数/无引擎与 source_status 中文映射，旧数据回退只保留引擎键并走 `engineName` 展示名映射；`ObservabilityView.vue` 沙箱状态列与筛选选项走中文 label；`RuntimesView.vue` 展示归档策略与可展开 `sources` 来源。
7. `src/domains/runtime/engine/sandbox_orphan_sweep.py`：旧 kill_failed 也纳入重扫路径。
8. 测试：`tests/runtime/test_issue_8062_runtime_governance.py` 覆盖 A/B/C/D/E/G；`tests/js/test_issue_8062_status_i18n.js` 覆盖 F 与模板清单文案；同步前端/语言包缓存版本棘轮。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 去重出口 | 后端统一去重，前端消费并展开 sources | 纯前端无法修正计数与接口一致性 |
| 去重键 | 设备归并键 + 归一化引擎名 | 避免不同物理设备同名误合并 |
| 归档默认 | 阈值默认 0 禁用，响应显式返回策略 | 不静默改变存量行为且可观测 |
| 存量凭据合并 | 默认 dry-run，仅 worker/非 repo，跳过 provider 引用 | 避免误删 sandbox/repo 凭据 |
| kill_failed 清理 | 超期先转 lost 再删除，保留期内保留 | 对齐 orphan sweep 终态语义 |

## 任务拆解
- [x] A 设备/引擎去重与 sources 展开
- [x] B 软归档动态阈值、默认过滤、恢复与策略可见
- [x] C 模板绑定引擎摘要字段与页面展示
- [x] D 凭据复用/重激活与存量合并 helper
- [x] E disabled 凭据与归档口径统一
- [x] F 管理台/观测页中文状态映射
- [x] G 云沙箱 kill_failed 清理覆盖
- [x] 回归测试与前端/契约/语言包棘轮
