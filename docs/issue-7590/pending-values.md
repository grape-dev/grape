# Pending Values — Issue #7590

All env-driven thresholds in `src/domains/runtime/project_info/builder.py`.
Code default = `None` (disabled) when env var not set; INFO log emitted on startup.
Production deployment MUST set these env variables.

## _PROJECT_INFO_API_TIMEOUT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_PROJECT_INFO_API_TIMEOUT` |
| 代码默认 | `None`（禁用=无超时；env 设正整数=秒级超时） |
| 环境变量 | `GRAPE_PROJECT_INFO_API_TIMEOUT` |
| 五源状态 | `<undecided: 需要 GitCode/GitHub API p99 时延实测>` |
| 来源 | 原硬编码 20s；env 化后默认禁用，生产须显式设置 |
| 影响 | urlopen timeout — API 仓库信息/分支列表/最新 commit 等所有 API 调用 |
| 待决策 | 需 GitCode API p99 时延实测后定超时 |

## _PROJECT_INFO_LOCAL_README_TIMEOUT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_PROJECT_INFO_LOCAL_README_TIMEOUT` |
| 代码默认 | `None`（禁用=无超时；env 设正整数=秒级超时） |
| 环境变量 | `GRAPE_PROJECT_INFO_LOCAL_README_TIMEOUT` |
| 五源状态 | `<undecided: 需本地 git ls-tree/show 时延实测>` |
| 来源 | 原硬编码 30s；env 化后默认禁用，生产须显式设置 |
| 影响 | `_run` timeout — 本地 bare repo `git ls-tree` / `git show` 读 README |
| 待决策 | 需本地 git 操作时延实测后定超时 |

## _B64_DETECT_MIN_LEN

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_B64_DETECT_MIN_LEN` |
| 代码默认 | `None`（禁用=不检测；env 设正整数=最小长度阈值） |
| 环境变量 | `GRAPE_PROJECT_INFO_B64_MIN_LEN` |
| 五源状态 | `<undecided: 需 README 内容编码分布实测>` |
| 来源 | 原硬编码 40；env 化后默认禁用 |
| 影响 | base64 编码检测最小长度 |
| 待决策 | 需 README 内容编码分布实测后定阈值 |

## _TITLE_MAX_LEN

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_TITLE_MAX_LEN` |
| 代码默认 | `None`（禁用=不截断；env 设正整数=截断长度） |
| 环境变量 | `GRAPE_PROJECT_INFO_TITLE_MAX` |
| 五源状态 | `<undecided: 需要 README 体量实测>` |
| 来源 | 原硬编码 120；env 化后默认禁用 |
| 影响 | 标题截断长度 |
| 待决策 | 需 README 体量实测后定截断阈值 |

## _FEATURE_MAX_LEN

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_FEATURE_MAX_LEN` |
| 代码默认 | `None`（禁用=不截断） |
| 环境变量 | `GRAPE_PROJECT_INFO_FEATURE_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | 原硬编码 200；env 化后默认禁用 |
| 影响 | 特性描述截断长度 |
| 待决策 | 需实测后定阈值 |

## _DIR_DESC_MAX_LEN

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_DIR_DESC_MAX_LEN` |
| 代码默认 | `None`（禁用=不截断） |
| 环境变量 | `GRAPE_PROJECT_INFO_DIR_DESC_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | 原硬编码 240；env 化后默认禁用 |
| 影响 | 目录描述截断长度 |
| 待决策 | 需实测后定阈值 |

## _FALLBACK_LINES_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_FALLBACK_LINES_MAX` |
| 代码默认 | `None`（禁用=不限） |
| 环境变量 | `GRAPE_PROJECT_INFO_FALLBACK_LINES_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | fallback 描述最大行数 |
| 待决策 | 需实测后定阈值 |

## _FALLBACK_DESC_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_FALLBACK_DESC_MAX` |
| 代码默认 | `None`（禁用=不截断） |
| 环境变量 | `GRAPE_PROJECT_INFO_FALLBACK_DESC_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | fallback 描述截断长度 |
| 待决策 | 需实测后定阈值 |

## _DIR_NOTES_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_DIR_NOTES_MAX` |
| 代码默认 | `None`（禁用=不截断） |
| 环境变量 | `GRAPE_PROJECT_INFO_DIR_NOTES_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | 目录备注截断长度 |
| 待决策 | 需实测后定阈值 |

## _TECH_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_TECH_MAX` |
| 代码默认 | `None`（禁用=不截断） |
| 环境变量 | `GRAPE_PROJECT_INFO_TECH_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | 技术栈描述截断长度 |
| 待决策 | 需实测后定阈值 |

## _FEATURES_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_FEATURES_MAX` |
| 代码默认 | `None`（禁用=不限） |
| 环境变量 | `GRAPE_PROJECT_INFO_FEATURES_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | 特性列表最大条数 |
| 待决策 | 需实测后定阈值 |

## _API_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_API_MAX` |
| 代码默认 | `None`（禁用=不限） |
| 环境变量 | `GRAPE_PROJECT_INFO_API_MAX` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | API 列表最大条数 |
| 待决策 | 需实测后定阈值 |

## _FEATURE_MIN_LINES

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_FEATURE_MIN_LINES` |
| 代码默认 | `None`（禁用=不限） |
| 环境变量 | `GRAPE_PROJECT_INFO_FEATURE_MIN_LINES` |
| 五源状态 | `<undecided>` |
| 来源 | env 驱动，默认禁用 |
| 影响 | 特性检测最小行数阈值 |
| 待决策 | 需实测后定阈值 |

## 已定案：_README_MAX_BYTES（env 驱动，env 未设=None=禁用+INFO 日志）

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_README_MAX_BYTES` |
| 代码默认 | `None`（禁用=读全文；env 设正整数=字节上限） |
| 环境变量 | `GRAPE_README_MAX_BYTES` |
| 来源 | 原硬编码 65536（64KB）；env 化后默认禁用，生产须显式设置 |
| 影响 | project_info 返回的 README 内容最大字节数 |
| 已定案 | 代码默认 None（禁用）+ env 覆盖；生产部署必须设置 |
