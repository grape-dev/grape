# Plan: Issue #5269 工作区仓库列表查询优化

## 改动拆解

| 文件 | 改动 |
|------|------|
| `src/api/frontend/shell/index.html` | 新增触发器 + body 级弹层（搜索、来源标签、列表）与样式；隐藏原生 select；bump app.js / i18n cacheVer |
| `src/api/frontend/shell/js/app.js` | `_providerOfRepo` / 来源多选筛选取交集；弹层渲染、定位、开关、选择；切换仓库时重置筛选 |
| `src/api/frontend/shell/locales/{zh,en}/app.json` | 新增 `repo.provider_all` |
| `tests/js/test_issue_5269_workspace_repo_filter.js` | 源码 + 来源判定行为回归 |
| `tests/api/test_frontend_cache_version_ratchet.py`、`test_i18n_locale_cache_ratchet.py` | 同步缓存版本与语言包指纹 |

## 关键决策

- **隐藏 select 而非删除**：`switchRepo`、403 自动换仓、深链落仓等多处依赖 `#repoSelect.options`，保留可避免行为分叉。
- **body 级弹层**：侧栏 collapsed 时 `.sb-sel` 会 `overflow:hidden`，移动端 `.sb` 有 `transform`，fixed 弹层挂 body 更稳。
- **来源筛选与平台分组同口径**：都用 `repo_key` 前缀，避免同一仓库在标签和分组里被判定成两个来源。

## 验证

- `node tests/js/test_issue_5269_workspace_repo_filter.js`
- `node tests/js/test_app_load_smoke.js`
- `python3 -m pytest tests/api/test_frontend_cache_version_ratchet.py tests/api/test_i18n_locale_cache_ratchet.py -q`
- `python3 scripts/check_frontend_syntax_target.py`