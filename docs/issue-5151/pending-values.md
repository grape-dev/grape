# Issue #5151 待决策数值（pending-values）

登记来源：PR #5476 QA 复审架构 B2 Critical（`_CHECKS_WORKFLOWS_CACHE_TTL` / `_CHECKS_WORKFLOWS_CACHE_MAX` /
内联驱逐下限与驱逐批量缺五源数值依据）。

五源口径：① 本项目已记录/既有实现；② 实际部署厂商文档默认值/限额；③ 已发布标准或 RFC；
④ 本项目实测数据（生产指标/基准/压测）；⑤ 明确业务要求。以下工作值仅 ①/⑤ 部分成立，
具体数值本身无命中，按 `<undecided>` 登记为待决策占位，非最终策略值；均保留环境变量覆盖入口。

## 待决策数值

| 常量 / 环境变量 | 位置 | 当前工作值 | 五源状态 | 定案所需证据 |
|---|---|---|---|---|
| `_CHECKS_WORKFLOWS_CACHE_TTL_DEFAULT` / `GRAPE_GITREPO_CHECK_WORKFLOWS_CACHE_TTL` | `src/api/git_repo_api.py` | `60.0`s（env 可覆盖，非法/非正回落默认） | `<undecided: needs workflows-probe hit-rate/staleness measurement>` | 采集空结果路径 workflows 探针命中率与可接受陈旧窗口（空结果诊断从有 workflow 变无 workflow 的容忍时延），确认 TTL |
| `_CHECKS_WORKFLOWS_CACHE_MAX_DEFAULT` / `GRAPE_GITREPO_CHECK_WORKFLOWS_CACHE_MAX` | `src/api/git_repo_api.py` | `256` 条（env 可覆盖） | `<undecided: needs workflows-probe memory-budget measurement>` | 采集单进程并发探测的仓库键基数峰值与单条目内存开销，结合进程内存预算定上限 |
| `_CHECKS_WORKFLOWS_CACHE_MIN_CAPACITY` | `src/api/git_repo_api.py` | `16`（驱逐触发容量下限） | `<undecided: needs workflows-probe memory-budget measurement>` | 确定小容量部署的最小缓存容量，避免 env 设小值时驱逐逻辑退化 |
| `_CHECKS_WORKFLOWS_CACHE_EVICT_MIN` | `src/api/git_repo_api.py` | `4`（单次驱逐最少条目数） | `<undecided: needs workflows-probe memory-budget measurement>` | 结合单条目开销与驱逐频率测量，评估批量驱逐的摊销成本 |
| `_CHECKS_WORKFLOWS_CACHE_EVICT_DIVISOR` | `src/api/git_repo_api.py` | `4`（单次驱逐批量为上限的 `//4`） | `<undecided: needs workflows-probe memory-budget measurement>` | 同驱逐批量测量：确定超限后一次驱逐多少比例可避免频繁驱逐与命中率抖动 |

## 已定案（非待决策）

| 常量 | 位置 | 值 | 依据 |
|---|---|---|---|
| `_CHECKS_MIN_SHA_LEN` | `src/api/git_repo_api.py`（源自 `src/kernel/sha_snapshot.MIN_SHA_LEN`） | `7` | 仓库既有缩写 sha 最小长度单源定义 |
| `_CHECKS_SHA_HEX_MAX_LEN` | `src/api/git_repo_api.py` | `40` | Git SHA-1 十六进制对象格式标准长度 |
| `_CHECKS_PR_NUMBER_MAX_DIGITS` | `src/api/git_repo_api.py` | `9` | 既有纯数字 ref 作为 PR 号候选的实现上限（`[0-9]{1,9}`），仅抽具名常量不改语义 |

## 定案采集路径

1. 对 GitCode Actions 仓库空结果（`/actions/runs total_count=0`）路径按仓库统计 workflows 探针
   命中率与连续命中时长，并结合空结果诊断可接受陈旧窗口定 TTL。
2. 统计并发探测请求的仓库键基数峰值、单条目开销与驱逐频率，在进程内存预算内回填 MAX、
   下限、驱逐批量及比例常数。
3. 回填本表与代码注释，移除代码处 `<undecided>` 占位；未定案期间可用 env 调整（正数生效）。