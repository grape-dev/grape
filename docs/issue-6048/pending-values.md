# Issue #6048 待决策数值（pending-values）

落地来源：MR !3084 第 1 轮线上清单 B2（占位法，同 !3080 第 1 轮口径）整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `DEFAULT_ALERT_THRESHOLD = 5`（`src/kernel/create_task_metrics.py`，定义处，env
  `GRAPE_CREATE_TASK_FAIL_ALERT_THRESHOLD` 可覆盖）：
  <undecided: 需连续失败告警的运营需求/误报率测量
  （阈值过低→重复告警噪音，过高→漏报真实连续故障）>。当前 5 为临时工作值。

- `_MAX_THRESHOLD = 1000`（同上文件定义处，env
  `GRAPE_CREATE_TASK_FAIL_ALERT_MAX_THRESHOLD` 可覆盖）：
  <undecided: 需与告警阈值一起按误报率测量定案（防误配畸大值）>。
  当前 1000 为临时工作值。

- `_STREAK_WINDOW_S = 3600.0`（同上文件定义处，env
  `GRAPE_CREATE_TASK_STREAK_WINDOW_SECONDS` 可覆盖；CS4-22 引入的连续失败
  计数时效窗口，复用 repo_archive_watch 的窗口清理手法）：
  <undecided: 需仓库基数峰值与连续失败告警时效实测
  （窗口过长→陈旧计数误累计，过短→跨窗口漏告警）>。当前 3600.0 为临时工作值。

- `_STREAK_STATE_CAP = 4096`（同上文件定义处，去重/计数状态表容量上限，
  与 repo_archive_watch 的 4096 档位对齐，env
  `GRAPE_CREATE_TASK_STREAK_STATE_CAP` 可覆盖，下限 16；R2 CS-02/CS-05：
  超限时先淘汰窗口外键、仍超限按最旧时间戳强制淘汰至 cap——窗口内全新鲜
  也淘汰最旧，否则 per-repo 键无界增长）：
  <undecided: 需告警状态表容量与内存测量（单进程活跃仓库基数峰值）>。
  当前 4096 为临时工作值（2^12 常规档位，非 measured 值）。
