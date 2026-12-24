# Plan: Issue #7147 — 镜像 Go 工具链装配 + PATH 优先级 + 只告警探测

## 切片
1. **切片 1（红→绿）**：新增 `scripts/go_toolchain_probe.py`，解析 `go.mod` 的 `go` 指令与 `go version` 输出，版本低时输出「期望 / 实际 / 处置建议」，任何分支 `exit 0`。
2. **切片 2**：`scripts/start-worker.sh` 在 `exec` 前调用探测并写 worker 日志（`|| true`，不阻断）；PATH 显式把 `/usr/local/go/bin` 插到系统 PATH 之前、venv/local 之后；`scripts/install-worker.sh` 生成的 systemd unit 与启动脚本、`deploy/systemd/grape-worker-server.service` 与 `scripts/grape-systemd-run.sh` 同样覆盖 PATH 与探测；探测以任务工作区根目录为目标，不限层数扫描其中已检出的 `go.mod`（跳过 .git/vendor/.venv 等目录，上限 200 个模块）。
3. **切片 3**：`deploy/Dockerfile` 新增独立 `go-toolchain` 构建阶段：下载官方 tarball、sha256 校验、解到 `/usr/local/go`、`GOTOOLCHAIN=local` 下 best-effort 预热固定版本模块缓存；运行镜像 `COPY --from` 带入工具链与缓存，`ENV` 设 PATH 优先级、`GOTOOLCHAIN=auto`、`GOPROXY`、`GOMODCACHE`。

## 设计要点
- 版本与校验和均可用 `--build-arg` 覆盖：`GO_VERSION` / `GO_SHA256_AMD64` / `GO_SHA256_ARM64` / `GOPROXY_URL` / `GO_WARM_MODULES`（默认固定 `golang.org/x/mod@v0.20.0`）；回滚口径 = 镜像 tag 回退，无需改代码。
- 预热失败只 `echo warning`，阶段仍成功（对齐 codegraph / templates 的 best-effort 风格）。
- 探测脚本独立于 `deploy_preflight.py`：后者 `exit 1` = 不得启动，本脚本始终 `exit 0`，不得成为硬门禁。

## 测试 seam
- `tests/scripts/test_issue_7147_go_probe.py`：直接导入脚本的函数测解析/比较；用临时 `go.mod` + 假 `go` 可执行文件跑子进程，断言告警文案与「始终 exit 0」契约。

## 提交拆分（TDD 红/绿）
- `docs(#7147)`: spec / plan / task
- `test(#7147)`: 探测脚本用例（先红）
- `feat(#7147)`: 探测脚本 + start-worker 接入
- `feat(#7147)`: Dockerfile 工具链装配与 PATH / 模块缓存