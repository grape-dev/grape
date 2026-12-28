# Issue #5418 待决策数值（pending-values）

## pending：GRAPE_A2A_DISPATCH_TIMEOUT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/a2a_dispatch.py` |
| 代码默认 | `None`（env 未设时禁用超时，wait_for 等到完成） |
| env 变量 | `GRAPE_A2A_DISPATCH_TIMEOUT` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需 bus.emit(handoff) 端到端 p99 实测后收敛>` |
| 测量需求 | 测量 bus.emit(handoff) 端到端 p99 耗时 |

## pending：GRAPE_COMMENT_WEAK_WEIGHT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/pipeline/comment_semantic_routing.py` |
| 代码默认 | `None`（env 未设时禁用语义分类） |
| env 变量 | `GRAPE_COMMENT_WEAK_WEIGHT` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测弱词/强词区分度>` |
| 测量需求 | 测量建议类弱词与强词的区分度，确定合理权重比 |

## pending：GRAPE_COMMENT_STRONG_WEIGHT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/pipeline/comment_semantic_routing.py` |
| 代码默认 | `None`（env 未设时禁用语义分类） |
| env 变量 | `GRAPE_COMMENT_STRONG_WEIGHT` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测强词单命中定类门槛>` |
| 测量需求 | 测量强词单命中能否独立定类，确定合理权重 |

## pending：GRAPE_COMMENT_EXPLICIT_WEIGHT

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/pipeline/comment_semantic_routing.py` |
| 代码默认 | `None`（env 未设时禁用语义分类） |
| env 变量 | `GRAPE_COMMENT_EXPLICIT_WEIGHT` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测显式前缀优先级>` |
| 测量需求 | 测量显式前缀与词面命中的优先级关系，确定合理权重 |

## pending：GRAPE_COMMENT_MIN_SCORE

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/pipeline/comment_semantic_routing.py` |
| 代码默认 | `None`（env 未设时禁用语义分类） |
| env 变量 | `GRAPE_COMMENT_MIN_SCORE` |
| 生产部署 | **必须设置**（B2 Critical 合规） |
| 五源状态 | `<undecided: 需实测定类门槛>` |
| 测量需求 | 测量强词单命中是否足以定类，确定合理门槛 |

**全部未定案**。代码不设硬编码默认值（B2 Critical 合规）。阈值纯 env 驱动，env 未设时
为 `None`（禁用对应功能）。生产部署必须设置这些 env 变量。
