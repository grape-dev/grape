# Issue #8062 — 任务拆解

- [x] A 同名引擎去重/设备统计单出口（同设备归并 + 归一化显示名，保留 sources，跨设备不合并）
- [x] B `ENGINE_DETACH_AFTER_SECONDS` 动态可配置启用（8h 建议口径）与策略可见性
- [x] B 软归档列表默认过滤 / include_archived / 心跳注册恢复（归档策略仅暴露启用阈值与 8h 建议值）
- [x] C 模板只读绑定引擎摘要字段（bound_engines）与模板页展示/无引擎文案
- [x] D 重复 active worker 凭据注册 reuse（非 active 保持不自动激活）+ 存量合并 dry-run/apply 方案（provider 引用失败 fail-closed）
- [x] E disabled 凭据下 runtime 口径统一与两接口计数对账
- [x] F 管理台 source_status 与观测页 sandbox state 中文映射
- [x] G 云沙箱账本 kill_failed 超期清理覆盖与 orphan sweep 重扫
- [x] 回归测试：同设备/跨设备去重、归档过滤与恢复、模板摘要、凭据复用合并、状态映射、账本清理
- [x] 前端 bundle/i18n 缓存版本棘轮同步
- [x] 评审整改：模板上下文拆分、owner 解析 fail-closed、展示层合并语义字段、归档/凭据合并引用校验、去重/凭据策略模块化
- [x] 评审整改：归档守卫状态词表派生 kernel、引用判官收敛并覆盖 id/uid 双轨与解析失败 fail-closed、锁外预取引用索引、合并审计实际重指向计数
