# Issue #6045 待决策数值（pending-values）

落地来源：MR !3084 第 1 轮线上清单 B2（占位法，同 !3080 第 1 轮口径）整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `_ALERT_WINDOW_S = 60.0`（`src/domains/runtime/engine/repo_archive_watch.py`，
  定义处，env `GRAPE_REPO_ARCHIVE_ALERT_WINDOW_SECONDS` 可覆盖）：
  <undecided: 需告警去重窗口的告警量/时效测量
  （窗口过短→同一归档事件重复告警，过长→新事件被误去重）>。
  当前 60.0 为临时工作值。

- `_ALERT_STATE_CAP = 4096`（同上文件定义处，env
  `GRAPE_REPO_ARCHIVE_ALERT_STATE_CAP` 可覆盖；R2 CS-02：超限时先淘汰
  窗口外键、仍超限按最旧时间戳强制淘汰至 cap（窗口内全新鲜也淘汰最旧）；
  原 `4096` 内联上限提取为
  常量后的登记）：
  <undecided: 需告警状态表容量与内存测量（单进程 (repo,source,request_id)
  去重键基数峰值）>。当前 4096 为临时工作值（2^12 常规档位，非 measured 值）。
