# Issue #7861 — Pending values / decisions

9 个读链路 TTL 的默认值/上界暂无实测，按 `<undecided: 命中率/陈旧容忍度测量>` 占位上线；env 可配且保留上界。

| Env | 位置 | 当前默认 / 上界 | 待决策测量 |
|---|---|---|---|
| `PLUGIN_CATEGORY_CACHE_TTL` | `src/domains/mgmt/routes/plugins.py` | 60s / 600s | 分类表变更频率 + 缓存命中率 + 可接受陈旧窗口 |
| `PLUGIN_USAGE_CACHE_TTL` | `src/domains/mgmt/routes/plugins.py` | 60s / 600s | 节点 usage 聚合命中率 + 可接受陈旧窗口 |
| `SKILL_FEATURED_CACHE_TTL` | `src/domains/mgmt/routes/skills.py` | 30s / 300s | 精选页命中率 + 可接受陈旧窗口 |
| `SKILL_AGENT_STATS_CACHE_TTL` | `src/domains/mgmt/routes/skills.py` | 30s / 300s | agent-stats 命中率 + 可接受陈旧窗口 |
| `SKILL_AI_FILL_CACHE_TTL` | `src/domains/mgmt/routes/skills.py` | 600s / 3600s | ai-fill 重复请求率 + 可接受陈旧窗口 |
| `SKILL_PLUGIN_SOURCE_CACHE_TTL` | `src/domains/mgmt/plugins/registry.py` | 30s / 600s | 插件安装/启停写路径频率 + 来源映射命中率/陈旧窗口 |
| `SKILL_CATEGORY_CACHE_TTL` | `src/domains/mgmt/user/db.py` | 60s / 600s | 技能分类变更频率 + 命中率/陈旧窗口 |
| `CATEGORY_DICT_CACHE_TTL` | `src/domains/mgmt/user/db.py` | 60s / 600s | 分类字典命中率 + 可接受陈旧窗口 |
| `SKILL_SCENE_STATS_CACHE_TTL` | `src/domains/mgmt/user/db.py` | 30s / 300s | 场景映射命中率 + 可接受陈旧窗口 |

Owner / next step: 上线后读取各 `TTLCache.stats()` 命中/未命中与非预期陈旧反馈，按测量结果回填默认值与上界。