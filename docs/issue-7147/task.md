# Task: Issue #7147

## I1 · 镜像 Go 工具链装配
- [ ] `deploy/Dockerfile` 新增 `go-toolchain` 阶段（`ARG GO_VERSION` 默认 1.26.11、amd64/arm64 sha256）
- [ ] 官方 tarball 下载 + `sha256sum -c` + 解到 `/usr/local/go` + `go version` 自检
- [ ] 运行镜像 `COPY --from` 带入 `/usr/local/go` 与 `/root/go/pkg/mod`
- [ ] 保留系统旧 go（不 purge / 不删除 `/usr/bin/go`）

## I2 · PATH 优先级
- [ ] 运行镜像 `ENV PATH`：`/opt/grape/.venv/bin:/root/.local/bin:/usr/local/go/bin:...:/usr/bin:...`
- [ ] `scripts/start-worker.sh` PATH 拼接复核：`/usr/local/go/bin` 显式置于系统 PATH 前，并注释原因
- [ ] 自检 `which go` / `go version` 指向装配版本

## I3 · 环境与模块缓存
- [ ] `GOTOOLCHAIN=auto`、`GOPROXY`（内网/镜像优先、`direct` 兜底）、`GOMODCACHE=/root/go/pkg/mod`
- [ ] 模块缓存预热独立阶段，失败不阻断、输出可读告警
- [ ] PR 附镜像体积 / 构建时长 before-after（含无 docker 时的组件级实测说明）

## I4 · 启动期只告警探测
- [ ] `scripts/go_toolchain_probe.py`：解析 go 指令、实际 go version、版本比较、差异输出「期望/实际/处置建议」
- [ ] 始终 `exit 0`；`scripts/start-worker.sh` 启动期调用写日志
- [ ] 不并入 `scripts/deploy_preflight.py`
- [ ] `tests/scripts/test_issue_7147_go_probe.py` 覆盖解析 / 比较 / 不阻断契约

## 收尾
- [ ] 自审查（5 轴 + 增量敏感扫描）
- [ ] Step 5b 同段竞争预检
- [ ] 建 PR（base=dev-liufei，快照 bb7b4cdd）
- [ ] Issue 评论 + A2A QA