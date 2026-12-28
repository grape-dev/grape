# Issue #7692 待决策数值（pending-values）

## pending：ISSUE_BACKFILL_ITEM_INTERVAL

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/issue_backfill.py` |
| 代码默认 | `None`（env 未设时禁用节流，逐条立即派发） |
| env 变量 | `ISSUE_BACKFILL_ITEM_INTERVAL` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测上游 API 限流阈值与合理节流间隔>` |
| 测量需求 | 测量 GitCode API 实际限流阈值，确定安全节流间隔 |

## pending：ISSUE_BACKFILL_STALE_SECONDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/issue_backfill.py` |
| 代码默认 | `None`（env 未设时禁用僵尸批次检测） |
| env 变量 | `ISSUE_BACKFILL_STALE_SECONDS` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测单仓 issue 枚举+派发 P99 耗时>` |
| 测量需求 | 测量单仓 issue 枚举+派发 P99 耗时，确定僵尸批次容忍时长 |

## pending：ISSUE_BACKFILL_REUSE_WINDOW_SECONDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/issue_backfill.py` |
| 代码默认 | `None`（env 未设时禁用复用，每次触发新批次） |
| env 变量 | `ISSUE_BACKFILL_REUSE_WINDOW_SECONDS` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测 webhook 重投窗口>` |
| 测量需求 | 测量 GitCode webhook 实际重投窗口，确定复用窗口大小 |

## pending：OPEN_ISSUES_PER_PAGE / OPEN_ISSUES_MAX_PAGES / OPEN_ISSUES_TIMEOUT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/vcs/api_client.py` |
| 代码默认 | `None`（env 未设时调用方必须显式传参，否则 ValueError） |
| env 变量 | `OPEN_ISSUES_PER_PAGE` / `OPEN_ISSUES_MAX_PAGES` / `OPEN_ISSUES_TIMEOUT` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测上游分页上限与合理枚举范围>` |
| 测量需求 | 测量 GitCode API per_page 上限与单仓 issue 数量分布 |

**全部未定案**。代码不设硬编码默认值（B2 Critical 合规）。阈值纯 env 驱动，env 未设时
为 `None`（禁用对应功能或拒绝调用）。生产部署必须设置这些 env 变量。
