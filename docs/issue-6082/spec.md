# Spec: Issue #6082 — run 落盘登记 input.json 为 artifact 并回填 meta.input_hash

> 来源：Issue #6082 正文 + 用户反馈 24929（来源技能 clean-persist）+ Issue Agent Spec。
> 目标分支：`weekly-mys`。前置同型单：#5217（run stage meta 同轮一致）、#5928（run 阶段日志读取）。

## 目标

workflow 引擎在 `runs/<id>/` 落盘时将 `input.json` 登记为 run artifact，并同步在
run 级 `meta.json` 写入 `input_hash`，使 clean_persist 收据的「上游零篡改」一项可被
下游独立重算核验。

## 背景 / 现状

Issue #531 / run 581 clean 段中 qa 与 sre 交叉确认：

- `runs/<id>/input.json` 未登记为 run artifact → artifact 接口按 stage+path 取回返回 404；
- `meta.input_hash` 为空 → 「上游零篡改」没有可独立重算的锚点；
- clean_persist 收据只能以 `01_clean/out.json` 与 meta 为准并显式声明「不可验」。

## 接入边界（跨仓，必须诚实声明）

`runs/<id>/` 的落盘、run → `task_dir` 映射、artifact 接口都在**任务编排运行时（vod 服务）**，
不在本仓。本仓 `grape` 依据 #5217 / #5928 同型口径，交付：

1. **唯一共享实现** `src/domains/runtime/engine/run_input_artifact.py`；
2. **接入契约** `docs/issue-6082/integration.md`（vod 侧落盘 / 取回 / 读 meta 三处改动）；
3. **载荷契约** `docs/issue-6082/artifact.schema.json`；
4. **run 级用例** `tests/runtime/test_issue_6082_run_input_artifact.py`。

生产闭环（artifact 接口不再 404、收据真实可核验）依赖 vod 侧按接入契约接线并部署，
本 PR 不宣称生产已修复。

## 范围

### In

- `run_input_artifact.py`：登记（写 `meta.input_hash` + `artifacts.json` 清单）、按
  stage+path 取回、sha256 独立重算、收据项构造与「不可验」告警、路径安全、原子写。
- 契约文档 + 载荷 schema + 31 条 run 级用例。

### Out

- 不改 vod 侧 artifact 路由与 run 落盘流程（另一个仓库）。
- 不改 clean-persist / clean-coding 技能流程与业务对账规则（grape-skills 资产）。
- 不改 engine 清洗算法、统计逻辑与 `01_clean/out.json` 内容。

## Acceptance Criteria（本仓交付面）

- [x] 登记后 `input.json` 可按 stage+path 取回（共享实现 `resolve_artifact` / `read_artifact`）；
      登记前显式 `RunArtifactNotFound`（等价 404 语义）。
- [x] `meta.input_hash` 非空且与 artifact 内容一致，可用 `verify_input_integrity` 独立重算。
- [x] 缺登记 / 缺文件时收据显式 `verifiable=False` + `code` + `warning` 并 `log.warning`。
- [x] 新增 run 级用例：登记取回 + hash 非空一致 + 篡改检测 + 不可验分支。
- [ ] 生产闭环「artifact 接口不再 404」——依赖 vod 侧接线部署，本仓范围外。

## 风险与缓解

| Risk | Impact | Mitigation |
|------|--------|------------|
| 存量 run 无登记/hash | Med | 核验侧返回 `verifiable=False` + `input_hash_missing`，绝不静默判通过 |
| 并发登记写坏 meta/清单 | Med | 进程内 path 级锁 + best-effort `fcntl` + 同目录 tmp `os.replace` |
| 路径来自运行时不可信 | High | 拒绝 `..` / 绝对路径 / 符号链接逃逸（`realpath` 前缀校验） |
| input 内容被替换 | High | sha256 锚点 + 现场重算，篡改暴露 `input_hash_mismatch` |