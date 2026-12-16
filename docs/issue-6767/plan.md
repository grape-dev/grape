# Issue #6767 方案设计（plan）

## 1. 归一化

`log_signatures.normalize_message` 按固定顺序替换实例相关值：URL → uuid → ISO 时间戳 →
日期 → `trace_id/runtime_id/...` 键值 → 长 hex → 数字，最后折叠空白。`signature_for`
在消息前加组件前缀，避免不同模块同文案被合并。超长结果截断并附内容哈希。

## 2. 指纹库

新表 `grape_t_obs_log_signatures`（insight 域，`grape_t_` 前缀 + 字符串主键，禁自增 id）。
`baseline_rate` 是近 `BASELINE_WINDOW` 个窗口的滚动均值，`windows_seen` 用于判基线成熟度。
`bind_issue` 供人工/agent 回写 `signature → issue_number`。

## 3. 单窗判定

`record_window(counts, window_key)` 在一个事务内逐 signature：

- 新 signature → 插入并进入 `created`（新建候选）；
- 已映射 → `recur_count += 1`（同一 `window_key` 重放不重复累计）；
- 本窗计数 > `baseline_rate × SPIKE_MULTIPLIER` 且基线已成熟 → 进入 `spikes`；
- 汇总 `stats` 与「跳过/新建/告警」`summary`。

`window_key` 让巡检循环重启后按同窗重放保持幂等。

## 4. 巡检循环

`patrol_once(interval_sec)` 聚合 `obs_log` 上一窗 W/E 消息 → `record_window`。
`start_insight_tasks` 起 `obs_log_patrol` 循环，间隔由 `OBS_LOG_PATROL_INTERVAL_SEC`
控制（默认 3600s，0 关闭），循环健康走 `loops` 的 `obs_log_patrol`。

## 5. 迁移

`_NEW_TABLES` 覆盖新装库；存量库由注册式迁移 `202612160001` 建表
（`ensure_table`/`verify_table` 幂等，SQL 住属主域 insight）。

## 测试 seam

- `normalize_message` / `signature_for`：同族跨实例一致、不同族分离。
- `record_window`：新建 → 回写映射 → 复发累计；同窗幂等；突增告警；自证统计。
- `aggregate_window`：`obs_log` 同族消息聚合为一个 signature。