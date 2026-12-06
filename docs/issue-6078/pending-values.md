# Issue #6078 待决策数值（pending-values）

落地来源：MR !3080 第 1 轮线上清单 B2（Critical）占位法整改。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `DEFAULT_WINDOW_SECONDS = 24 * 3600`（`src/domains/runtime/pipeline/comment_increment.py`，
  env `GRAPE_COMMENT_INCREMENT_WINDOW_SECONDS` 可覆盖）：
  <undecided: 需要「同 issue 重复评论」真实间隔分布实测
  （窗口过长会放过隔天重复，过短会漏挡当天重复）>。当前 86400 为临时工作值。

- `_SCAN_LIMIT = 200`（同上文件定义处，env
  `GRAPE_COMMENT_INCREMENT_SCAN_LIMIT` 可覆盖）：
  <undecided: 需要 events 表 (repo,issue) 行数分布与 cursor 批读 p95 实测定界
  （硬上限，防 fetchall 长扫描持锁）>。当前 200 为临时工作值。

- `_DIGEST_CHARS = 16`（同上文件定义处，env
  `GRAPE_COMMENT_INCREMENT_DIGEST_CHARS` 可覆盖）：
  <undecided: 需要 events 表规模与指纹碰撞实测（16 hex=64bit，事件量级 << 2^32，
  工作值安全但未定稿）>。当前 16 为临时工作值。

- `_DOCS_MAX_FILES_DEFAULT = 200`（`src/domains/runtime/project_info/builder.py`，
  env `PROJECT_INFO_DOCS_MAX_FILES` 可覆盖）：
  <undecided: 需要仓库 docs 文件数分布（p95）实测来收敛
  （超限文档静默截断，影响 project-info 召回面）>。当前 200 为临时工作值。

- `_DOCS_MAX_FILE_BYTES_DEFAULT = 262144`（同上文件，env
  `PROJECT_INFO_DOCS_MAX_FILE_BYTES` 可覆盖）：
  <undecided: 需要单文档字节数分布与读取耗时实测来收敛>。当前 256KiB
  为临时工作值。

- `_DOCS_MAX_HEADINGS_DEFAULT = 80`（同上文件，env
  `PROJECT_INFO_DOCS_MAX_HEADINGS` 可覆盖）：
  <undecided: 需要单文档标题数分布实测来收敛>。当前 80 为临时工作值。

- `_HASH_CHUNK_BYTES = 65536`（`src/domains/runtime/engine/run_input_artifact.py`，
  env `RUN_INPUT_HASH_CHUNK_BYTES` 可覆盖）：
  <undecided: 需要典型 run_dir/input.json 大小分布与 64KiB vs 其他块大小的
  哈希耗时实测来收敛>。当前 65536 为临时工作值。
