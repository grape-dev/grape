# Pending Values — Issue #6890

## 已定案：_JOBS_MAX（有值默认 6 + env 覆盖）

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/mgmt/scene_env_detect.py` |
| 变量 | `_JOBS_MAX` |
| 代码默认 | `6`（并发识别任务上限） |
| 环境变量 | `GRAPE_CUSTOM_ENV_DETECT_JOBS_MAX` |
| 行为验证 | `tests/api/test_scene_custom_env_detect.py` 验证并发裁剪行为 |
| 影响 | 容量裁剪 |
| 已定案 | 有值默认 6 + env 覆盖；非 None=禁用 |

## 已定案：_JOB_TTL_SECONDS（有值默认 600 + env 覆盖）

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/mgmt/scene_env_detect.py` |
| 变量 | `_JOB_TTL_SECONDS` |
| 代码默认 | `600`（10 分钟 TTL） |
| 环境变量 | `GRAPE_CUSTOM_ENV_DETECT_JOB_TTL` |
| 行为验证 | `tests/api/test_scenes_custom_env_routes.py` 验证过期判定行为 |
| 影响 | 过期判定 |
| 已定案 | 有值默认 600 + env 覆盖；非 None=禁用 |

## 已定案：_JOB_TOMBSTONE_SECONDS（有值默认 2 + env 覆盖）

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/mgmt/scene_env_detect.py` |
| 变量 | `_JOB_TOMBSTONE_SECONDS` |
| 代码默认 | `2`（过期后 2 秒墓碑窗口，窗口内 expired 仍可查） |
| 环境变量 | `GRAPE_CUSTOM_ENV_DETECT_TOMBSTONE_SECONDS` |
| 行为验证 | `tests/api/test_scenes_custom_env_routes.py` 验证 expired/剪枝时机行为 |
| 影响 | 剪枝时机 = TTL + tombstone |
| 已定案 | 有值默认 2 + env 覆盖；非 None=禁用 |

## DBX_MAX_SANDBOXES / DBX_DEFAULT_SANDBOXES

| 属性 | 值 |
|------|-----|
| 文件 | `src/api/frontend/app/src/views/RuntimesView.vue` |
| 变量 | `DBX_MAX_SANDBOXES` / `DBX_DEFAULT_SANDBOXES` |
| 代码默认 | `null`（env 未设=禁用） |
| 环境变量 | `VITE_DEVBOX_MAX_SANDBOXES` / `VITE_DEVBOX_DEFAULT_SANDBOXES` |
| 五源状态 | `<undecided: 上限 20 缺后端约束确认>` |
| 来源 | 前端经验值（后端仅见默认 10，上限 20 未确认） |
| 待决策 | 需后端沙箱配额上限约束确认 |
