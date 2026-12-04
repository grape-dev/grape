# Issue #4913 / #5165 数值决策记录（草案·待复核签署）

状态：待复核（草案由 Neko-chan 整改轮提交，平台 B2 Critical 整改配套）
依据：架构守护 v3 B2（数值五源）平台裁决 2026-12-01 PR !2692 第 1~3 轮。
第 3 轮起按平台修复选项②落地：三处估计值（指纹窗口 1800 / 缓存容量 256 /
探针预算 5s）均已改为 env 可覆盖（A2A_FINGERPRINT_WINDOW_SECONDS /
GRAPE_DIFF_CACHE_MAX / GRAPE_DIFF_PROBE_TIMEOUT_SECONDS），默认值在代码注释
与下文标注 `<undecided: 需要何种测量>`；补「同 payload 跨窗口重放开新事件」
回归用例。签署后本文件即成为五源①生效记录（不签署也已按选项②闭环）。

## 1. A2A_FINGERPRINT_WINDOW_SECONDS = 1800（src/api/a2a_dispatch_idempotency.py:98）

- 值与作用域：fingerprint 去重窗口，env 可覆盖（1–3600），全局。
- Rationale：对齐标准档任务超时基线 DEFAULT_TASK_TIMEOUT_SECONDS=1800s（timeout_policy.py:30）——窗口取值=任务从派发到终态的最长在途时距，保证同一执行轮内的重试/重放始终命中去重；窗口外同语义派发视为新一轮。后果上界：稀疏场景下 30 分钟内的「显式重发同语义派发」会被合并（dup_of 指向旧事件、不建新 task）；需要显式新一轮须换 payload 或等窗口过期。
- 待补测量：线上重复派发间隔分布（dup_of 命中时距直方图）、长轮任务（long/xlong 档）占比——若占比显著，将窗口改为按档位派生。
- 复核人：__________ 复核日期：__________

## 2. _RUN_ID_MAX_ATTEMPTS = 8（src/domains/runtime/engine/run_identity.py:33）

- 值与作用域：run_id 注册表 UNIQUE 冲突重试上限，全局。
- Rationale：uuid4 单次碰撞概率 ~2^-122，连续冲突只可能来自注册表/生成器异常；8 = 3 轮 × 常见并发重试 2~3 次的操作上界，超过即 RUN_ID_CONFLICT 转人工（fail-closed）。后果上界：极端并发下个别派发须人工介入，不做无界重试。
- 待补测量：注册表冲突告警的实际触发次数（上线后观察）。
- 复核人：__________ 复核日期：__________

## 3. timeout_policy.py 快照/心跳族数值（head 449644610 起 timeout_policy.py）

- 1.5×hb 活跃判据：与 3×hb stale 判据（derive_stale_window）成对递进的一半，单拍丢失+抖动仍活跃，两拍丢失进 stale。
- _DIFF_TTL_SECONDS=60：2× 默认心跳周期（30s），快照滞后 ≤2 拍。
- _DIFF_CACHE_MAX=256：256 × ≤2KB/条 = ≤512KB 常驻内存上界。
- subprocess timeout=5：本地 diff --stat 毫秒级的 10× 余量，远小于 60s 刷新粒度。
- diff-stat 截断 2000 / last_step max_text 1200 / lines[-5:] / todo[-20:]：载荷与展示预算，max_text 兜底。
- 待补测量：diff 快照实际命中率与体积分布（>512KB 等价场景出现则下调 _DIFF_CACHE_MAX）。
- 复核人：__________ 复核日期：__________

以上 rationale 均已以「数值来源」注释形式落在常量旁（代码旁五源口径）；签署后本文件即为正式决策记录。
