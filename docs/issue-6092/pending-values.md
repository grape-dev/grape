# Issue #6092 待决策数值（pending-values）

落地来源：MR !3080 第 1 轮线上清单 B2（Critical）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_SCENE_HEALTH_CACHE_TTL = 30.0`（`src/domains/mgmt/routes/scenes.py`，
  `_SCENE_HEALTH_CACHE_TTL` 定义处，env `SCENE_HEALTH_CACHE_TTL_SECONDS` 可覆盖）：
  <undecided: 需要场景健康探测 P95 耗时与列表刷新频率实测来收敛
  （TTL 内状态陈旧窗口=值本身）>。当前 30.0 为临时工作值。

- `_SCENE_HEALTH_CACHE_MAX_ENTRIES = 1024`（同上定义处，env
  `SCENE_HEALTH_CACHE_MAX_ENTRIES` 可覆盖）：
  <undecided: 需要单进程活跃 (repo,scene,user,节点签名) 基数峰值测量>。
  当前 1024 为临时工作值（2^10 常规档位，非 measured 值）。

## 代登记（归属其它 issue）

- `_STALE_CLOSING_SECONDS = 600` 归属 **Issue #6102**（pulls 合入后 issue
  自动关闭，定义于 `src/domains/runtime/pr_issue_auto_close.py`，env
  `STALE_CLOSING_SECONDS` 可覆盖）。本仓无 docs/issue-6102 目录，暂登记于此：
  <undecided: 需要合入后 issue close 的真实在途时长分布（p50/p99）实测来收敛
  （窗口过长拖慢重试，过短误判在途行陈旧）>。当前 600 为临时工作值。

其余 5 项（comment_increment 3 项 + project_info/builder 3 项 +
run_input_artifact 1 项，共 7 项数值）归属 **Issue #6078**，登记于
`docs/issue-6078/pending-values.md`。
