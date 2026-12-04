# 数值实测证据（B2 第三轮）— evidence-v2

- 环境：本地 `/root/wt-dev`，.venv，串行，sqlite test_sessions.db，模拟数据，
  网络打桩（VCS create_client / get_gitcode_token / download_user_attachment_file），
  不触生产/远端。脚本：`numeric_measure.py`（原始数字：`numeric_measure_raw.json`）。
- 纪律：不达标/不支持如实写；无法本地测量的子项明确标注「需要生产数据」。

---

## 实验 1：扫描上限 500（`service.py _PERSISTED_BASELINE_SCAN_LIMIT`）

- 方法：向 agent_tasks 种满 500 条同 repo+issue 失败记录（errors 均含目标
  error_code+reason），计时 `_persisted_baseline_failure_stats`（含 SQL LIMIT 500
  取数 + 全量行解析 + 计数）真实函数调用，n=200。
- 数据量：500 行（常量满量上界）。
- 结果：mean=4.5ms，p95=4.7ms，err=0（stats.count=500 断言通过，全部行被正确统计）。
- 结论（measured）：**500 规模下单次全量扫描耗时 ~4.5ms（p95 4.7ms），远低于
  健康检查可接受窗口（<100ms 量级），扫描上界 500 不构成熔断路径的时延瓶颈——实测支持该值。**

## 实验 2：代理 TTL 600s（`api_client.py COMMENT_ATTACHMENT_PROXY_TTL`）

- 方法：计时 `sign_comment_attachment_proxy` / `verify_comment_attachment_proxy`
  真实函数（HMAC-SHA256），n=10000；伪造签名验证全部拒绝（err=10000 即 100% 拒绝，符合预期）。
- 结果：sign mean=0.003ms；verify(valid) mean=0.003ms；verify(forged) 100% 拒绝。
- 结论（measured）：**签名/校验成本 µs 级（0.003ms/次），TTL 时长对性能零负担——
  600s 纯粹是「限制签名地址外泄面 vs 覆盖回执消费跨度」的安全窗口选择，实测未发现
  支持缩短或加长的性能理由。**
- 诚实标注（不硬凑）：「单次任务装配/回执消费典型跨度 << 600s」无法在本地实测
  （本地无引擎，任务不出队；消费跨度需生产 agent 拉取回执的时间戳日志），
  该子项保持待决策：需要生产侧 agent 读取附件 URL 的时间跨度统计。

## 实验 3：缓存 TTL 300s（`prompt_builder.py _COMMENT_FILE_CACHE_TTL`）

- 方法：打桩 download（模拟 50ms 鉴权下载往返），三态计时
  `_collect_comment_files_for_injection` 真实装配入口：
  冷（缓存+转存幂等态全清，每次真下载，n=30）、热（缓存命中，n=200）、
  半冷（缓存失效但转存幂等命中，n=200）。
- 结果：冷 mean=53.3ms（p95 55.9ms）；热 mean=0.001ms；半冷 mean=2.5ms（p95 3.4ms）。
- 结论（measured）：**TTL 窗口内的缓存命中把单次附件装配从 ~53ms（含一次远端
  鉴权下载）降到 ~0.001ms（5 万倍量级）；流水线多个 agent（vod/issue/coding 注入
  同一 issue）在 300s 内装配同一 issue 时每个 agent 省 ~53ms 远端下载，且半冷回退
  仍只有 ~2.5ms——实测支持 300s 窗口覆盖单次流水线装配跨度。**
- 诚实标注：50ms 为模拟下载往返（打桩），真实网络下载会更长（秒级），300s 的
  实际收益按真实 RTT 线性放大；本地数字是收益下界。

## 实验 4：命中缓存 TTL 3600s（`issues_center.py _PENDING_REDIRECT_TTL_HIT`）

- 方法：构造本地归档存储 50 个 issue 目录（模拟单仓归档规模），计时
  `resolve_pending_attachment_redirect` 真实函数：冷（清缓存全量重扫，n=100）、
  热（TTL_HIT 命中，n=200）。
- 结果：冷 mean=0.553ms（p95 0.714ms）；热 mean=0.001ms。
- 结论（measured）：**命中缓存把单次 pending 重定向解析从 ~0.55ms（本地目录全量
  重扫）降到 ~0.001ms（约 500 倍）；命中即「目标已稳定」，3600s 长窗口避免同
  一旧链接每次正文渲染都触发重扫——实测方向性支持该值。**
- 诚实标注：本地为目录扫描模式；OBS 启用时冷路径是「前缀全量列举」（网络往返，
  成本远高于本地 0.55ms，本实验无法在不触远端的前提下测 OBS 枚举），3600s 在
  OBS 模式下的实际收益只会更大，本地数字是收益下界。

---

## 汇总

| 值 | 常量 | 实验 | 关键数字 | 实测结论 |
|---|---|---|---|---|
| 500 | `_PERSISTED_BASELINE_SCAN_LIMIT` | 实验 1 | 4.5ms / p95 4.7ms | 支持（<100ms 窗口） |
| 600s | `COMMENT_ATTACHMENT_PROXY_TTL` | 实验 2 | 0.003ms/签名 | 性能零负担；跨度子项需生产数据（待决策） |
| 300s | `_COMMENT_FILE_CACHE_TTL` | 实验 3 | 53.3ms → 0.001ms | 支持（命中省全量下载） |
| 3600s | `_PENDING_REDIRECT_TTL_HIT` | 实验 4 | 0.553ms → 0.001ms | 方向性支持（OBS 模式收益更大，未测） |
