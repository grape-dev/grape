# Issue #7861 — Pending values / decisions

9 个读链路 TTL 缓存改为 **env-only、默认禁用**：对应环境变量未设置、为空、非法或 `<= 0` 时缓存关闭（每次都走原查询），不内置任何默认 TTL 或上界数值。运维按实际测量结果显式设置正整数秒后启用。

| Env | 位置 | 未设置时 | 待决策测量 |
|---|---|---|---|
| `PLUGIN_CATEGORY_CACHE_TTL` | `src/domains/mgmt/plugins/read_cache.py` | 禁用（0s） | 分类表变更频率 + 缓存命中率 + 可接受陈旧窗口 |
| `PLUGIN_USAGE_CACHE_TTL` | `src/domains/mgmt/plugins/read_cache.py` | 禁用（0s） | 节点 usage 聚合命中率 + 可接受陈旧窗口 |
| `SKILL_FEATURED_CACHE_TTL` | `src/domains/mgmt/routes/skills.py` | 禁用（0s） | 精选页命中率 + 可接受陈旧窗口 |
| `SKILL_AGENT_STATS_CACHE_TTL` | `src/domains/mgmt/routes/skills.py` | 禁用（0s） | agent-stats 命中率 + 可接受陈旧窗口 |
| `SKILL_AI_FILL_CACHE_TTL` | `src/domains/mgmt/routes/skills.py` | 禁用（0s） | ai-fill 重复请求率 + 可接受陈旧窗口 |
| `SKILL_PLUGIN_SOURCE_CACHE_TTL` | `src/domains/mgmt/plugins/registry.py` | 禁用（0s） | 插件安装/启停写路径频率 + 来源映射命中率/陈旧窗口 |
| `SKILL_CATEGORY_CACHE_TTL` | `src/domains/mgmt/user/db.py` | 禁用（0s） | 技能分类变更频率 + 命中率/陈旧窗口 |
| `CATEGORY_DICT_CACHE_TTL` | `src/domains/mgmt/user/db.py` | 禁用（0s） | 分类字典命中率 + 可接受陈旧窗口 |
| `SKILL_SCENE_STATS_CACHE_TTL` | `src/domains/mgmt/user/db.py` | 禁用（0s） | 场景映射命中率 + 可接受陈旧窗口 |

## 观测出口（用于回填上述待决策值）

- Prometheus `/metrics`（由 `src/domains/insight/observability/__init__.py` 注册 `src/kernel/ttl_cache_metrics.py`）：
  - `grape_ttl_cache_hits_total{cache}`
  - `grape_ttl_cache_misses_total{cache}`
  - `grape_ttl_cache_invalidations_total{cache}`
  - `grape_ttl_cache_entries{cache}`
  - `grape_ttl_cache_ttl_seconds{cache}`
- `/health/realtime` 返回 `ttl_caches`（来自 `src/kernel/ttl_cache.py::all_stats()`，含 hits/misses/invalidations/evictions/entries/hit_rate/ttl_seconds/enabled）。
- 失效失败输出结构化日志事件 `ttl_cache_invalidate_failed`（`cache` / `error_type` / `error`）。

Owner / next step: 运维显式配置 TTL 并上线后，按上述指标采集命中率、条目数与陈旧反馈，决定是否把 TTL 变成默认值并给出上界依据。
## 已接受的陈旧边界（既有 `PLUGIN_CAP_CACHE_TTL`，非本次新增 env）

- `GET /api/plugins/agent/installed` 默认读取进程内能力缓存（`PLUGIN_CAP_CACHE_TTL`，默认 60s，上界 600s）；仅在**同进程**安装/启停/卸载/同步版本写路径上显式失效。
- 会话作用域请求（`tk_`/`tko_`，Agent 执行路径）强制绕过缓存；运行时插件面板统一带 `?refresh=true`；`prompt_builder` 的补装恢复指引固定带 `?refresh=true`。
- 其余用户级 / API Key 调用者默认接受不超过 TTL 的跨进程陈旧窗口（不保证跨进程即时可见）。待采集命中率与实际陈旧反馈后再决定是否收紧或调整默认 TTL。
