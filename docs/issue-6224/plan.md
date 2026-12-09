# Plan: Issue #6224 — repo_base 基线仓库规模透出与超时归因

## 方案

1. `_dir_size_bytes(path)` / `repo_base_scale(base)`：best-effort 统计 bare 仓库体积，
   失败返回 `repo_bytes=None`，不影响基线准备。
2. `_parse_fetch_progress_bytes(stderr)`：解析 `Receiving objects: ... X MiB` 拉取量。
3. `classify_fetch_timeout(repo_bytes, elapsed_sec, stderr)`：
   - 拉取量（落盘体积与进度字节取大）≥ 阈值（默认 256 MiB，`GRAPE_GIT_LARGE_REPO_BYTES`
     可覆盖）→ `large_repo`；
   - 低于阈值 → `network`；
   - 体积不可探测 → `unknown`。
   返回 `attribution` / `hint` / `fetch_bytes` / `threshold_bytes`。
4. `ensure_repo_base` 在 start/done/fail（含 exception 兜底）写 `repo_bytes`；
   `_fail` 命中 `GIT_FETCH_TIMEOUT` 时追加超时归因三字段，错误码语义不变。

## 兼容性

- 错误码 `GIT_FETCH_TIMEOUT`/`GIT_FETCH_NETWORK`/`CREDENTIAL_*` 全部不变。
- 默认 120s 超时不变；新增字段为纯增量，旧读者不受影响。
- 体积统计为只读 best-effort，失败仅 debug 降级。

## 测试

- 新增 `tests/runtime/test_issue_6224_repo_size_timeout_attribution.py`：
  体积统计、成功/超时日志字段、大仓/网络/未知归因、进度解析、阈值 env 覆盖。
- 回归 `test_issue_5006_repo_base_timeout.py`、`test_issue_6100_clone_username_derivation.py`。