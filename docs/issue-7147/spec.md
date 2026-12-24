# Spec: Issue #7147 — worker 运行时镜像 Go 工具链版本低于 go.mod 声明

> 来源：Issue Agent Spec（评论 210928143）、实施拆解（评论 210928845）| Coding 整理

## Objective
worker 运行时镜像必须自带与现网对齐的 Go 工具链，并在 PATH 上优先于系统旧版；
任务仓库声明 `go >= 1.21` 时 `go build` / `go test` 一次通过，无需人工改 PATH。

## 根因（双层）
1. `deploy/Dockerfile`（`FROM python:3.12-slim`）未装配任何 Go 工具链、`GOTOOLCHAIN`、`GOPROXY`、`GOMODCACHE`。
2. 运行时 PATH 上系统旧版 `go1.17.3`（`/usr/bin/go`）排在 `/usr/local/go/bin`（`go1.26.11`）之前，遮蔽新工具链。

只装新 Go 不调 PATH 顺序，现象不变（#5337 修复未落地的原因）。

## Scope
### In Scope
- 镜像固定版本装配 Go 工具链（`ARG GO_VERSION`，默认 1.26.11，与现网 `/usr/local/go` 对齐），官方 tarball + sha256 校验，支持 amd64 / arm64。
- PATH 优先级：`/usr/local/go/bin` 在 `/usr/bin` 之前，`/opt/grape/.venv/bin`、`$HOME/.local/bin` 仍在其前；镜像 `ENV PATH`、`scripts/start-worker.sh`、`scripts/install-worker.sh` 生成的 systemd unit `Environment=PATH` 与无 systemd 启动脚本均覆盖。
- `GOTOOLCHAIN=auto`、可达 `GOPROXY`（镜像优先、`direct` 兜底）、`GOMODCACHE=/root/go/pkg/mod`，模块缓存预热走独立构建阶段（模块版本固定）且失败不阻断。
- 启动期只告警探测脚本：扫描任务工作区下已检出的 `go.mod`（含嵌套仓库），对比 `go` 指令与 PATH 实际 `go version`，始终 `exit 0`；systemd `ExecStartPre` 与启动脚本均调用探测并写入日志。

### Out of Scope
- 不改任务调度 / 流水线引擎核心。
- 不动 `start-worker.sh` 既有 `PYTHONPATH` / `PYTHONHOME` 剥离逻辑。
- 不并入 `scripts/deploy_preflight.py` 的阻断路径。
- 不关闭同源 #6347，不复活 #5337 的旧实现。

## 验收
1. 声明 `go >= 1.21` 的仓库在 worker 内 `go build` / `go test` 一次通过，无需手工改 PATH。
2. `which go` / `go version` 指向镜像装配工具链。
3. 代理不可达时命中预置缓存或给出可读告警，不卡死、不阻断任务启动。
4. 探测告警在 worker 日志可见且不阻断启动。
5. PR 含镜像体积 / 构建时长 before-after 数据与镜像 tag 回滚口径。