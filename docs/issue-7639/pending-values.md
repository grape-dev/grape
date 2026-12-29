# Pending Values — Issue #7639

## 已定案：_UNCLAIMED_REQUEUE_MAX / _UNCLAIMED_SERVER_PICK_AFTER / _UNCLAIMED_REQUEUE_BACKOFF_SECONDS / _UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/service.py` |
| 变量 | `_UNCLAIMED_REQUEUE_MAX` / `_UNCLAIMED_SERVER_PICK_AFTER` / `_UNCLAIMED_REQUEUE_BACKOFF_SECONDS` / `_UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS` |
| 代码默认 | `3` / `2` / `30` / `300`（回队次数 / 挑单阈值 / 退避基数 / 退避封顶） |
| 环境变量 | `HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_MAX` / `HEALTH_STALE_QUEUED_UNCLAIMED_SERVER_PICK_AFTER` / `HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_BACKOFF_SECONDS` / `HEALTH_STALE_QUEUED_UNCLAIMED_REQUEUE_BACKOFF_CAP_SECONDS` |
| 行为验证 | `tests/runtime/test_issue_7625_unclaimed_broadcast_requeue.py` 验证回队/退避行为 |
| 影响 | 广播池无人认领时回队与指数退避 |
| 已定案 | 有值默认 3/2/30/300 + env 覆盖；env 设 0/负数→回退到默认 |

## DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/delivery_verify.py` |
| 变量 | `DEFAULT_DELIVERY_RECHECK_MAX_ROUNDS` |
| 代码默认 | `None`（禁用=不自动重扫；env 设正整数=轮次） |
| 环境变量 | `GRAPE_DELIVERY_RECHECK_MAX_ROUNDS` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要「清扫轮间隔 + 无 bundle 交付人工介入时延分布」测量，才能把默认轮次从
policy bound 收敛为实测上界；测量前代码默认 None（禁用），生产须显式设置 env。

## 已定案：env 驱动，env 未设=None=禁用+INFO 日志（同 1221-2 B2 终极配方）

代码不设硬编码默认值。阈值纯 env 驱动，env 未设时功能显式禁用 + INFO 日志
（不是 fail-open，不是硬编码默认）。生产部署时必须设置以下 env 变量。

### _GIT_DELIVERY_TRACKERS_LRU_MAX / _GIT_DELIVERY_PER_TASK_CALL_IDS_MAX

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/service.py` |
| 变量 | `_GIT_DELIVERY_TRACKERS_LRU_MAX` / `_GIT_DELIVERY_PER_TASK_CALL_IDS_MAX` |
| 代码默认 | 无（env 未设=None=禁用） |
| 环境变量 | `GRAPE_GIT_DELIVERY_TRACKERS_LRU_MAX` / `GRAPE_GIT_DELIVERY_PER_TASK_CALL_IDS_MAX`（`0`=禁用） |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

env 未设 → LRU eviction / per-task call_id 限制均禁用（None）→ INFO 日志 →
调用方跳过缓存边界检查（无界增长风险由部署方承担）。

### 定案依据

内存边界常量：用于限制工具调用关联缓存的进程内占用。纯 env 驱动，不设硬编码
默认值；生产部署必须设置。待主控长跑期单任务并发工具调用 P99 与任务缓存驻留
分布实测后设生产默认值。

### _README_MAX_BYTES（同 7590 已定案）

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/project_info/builder.py` |
| 变量 | `_README_MAX_BYTES` |
| 代码默认 | `None`（禁用=读全文；env 设正整数=字节上限） |
| 环境变量 | `GRAPE_README_MAX_BYTES` |
| 来源 | 原硬编码 65536（64KB）；env 化后默认禁用，生产须显式设置 |
| 影响 | project_info 返回的 README 内容最大字节数 |
| 已定案 | 代码默认 None（禁用）+ env 覆盖；生产部署必须设置 |

### _JOBS_MAX / _JOB_TTL_SECONDS / _JOB_TOMBSTONE_SECONDS（同 6890 已定案）

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/mgmt/scene_env_detect.py` |
| 变量 | `_JOBS_MAX` / `_JOB_TTL_SECONDS` / `_JOB_TOMBSTONE_SECONDS` |
| 代码默认 | `6` / `600` / `2`（并发上限 / 10 分钟 TTL / 2s 墓碑窗口） |
| 环境变量 | `GRAPE_CUSTOM_ENV_DETECT_JOBS_MAX` / `GRAPE_CUSTOM_ENV_DETECT_JOB_TTL` / `GRAPE_CUSTOM_ENV_DETECT_TOMBSTONE_SECONDS` |
| 行为验证 | `tests/api/test_scene_custom_env_detect.py` / `tests/api/test_scenes_custom_env_routes.py` |
| 影响 | 并发识别任务容量裁剪 / 过期判定 / 剪枝时机 |
| 已定案 | 有值默认 6/600/2 + env 覆盖 |