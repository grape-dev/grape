# CI 质量门禁接入计划

> This doc contains no real IP, domain, password, account or token.

| 项 | 内容 |
|---|---|
| 基准 | `dev` @ `83ce522da`（2026-12-29） |
| 关联 Issue | #48 |
| 结论先行 | 现有 CI 以「定向回归 + 静态门禁」为主，5 个工作流共 8 个 job，单 job 超时均为 20 分钟；全量单测、覆盖率门槛与构建校验尚未接入 CI。建议按「观测 → 分域并行 → 阈值门禁 → 供应链扫描」四阶段渐进接入，避免一次性全量门禁导致 PR 长期红 |

## 1. 现状清单

| 工作流 | job 数 | 触发 | 主要执行内容 | 覆盖率 / 构建 |
|---|---|---|---|---|
| `lint.yml` | 1 | push / PR | `make lint`、指定 pytest 回归、`tests/js` 源断言、历史深度自证 | 无 |
| `lock-regression.yml` | 1 | push / PR | 6 个锁与并发固定用例 | 无 |
| `windows-smoke.yml` | 2 | push / PR | Windows 冒烟与 worker onboard；`linux-backend` 回归 | 无 |
| `worktree-archive-regression.yml` | 1 | push / PR | worktree 归档、守卫、凭据通道回归 | 无 |
| `inbox-mysql.yml` | 2 | push / PR | 隔离 MySQL 8.0 服务的收件箱与索引迁移用例 | 无 |

本地可用命令（见 `Makefile` 与 `.coveragerc`）：

```bash
make gate-env                                       # 门禁工具链探测（不可用退出 3）
make test                                           # 全量 pytest tests/ -v
python -m pytest tests/ --cov                       # 行覆盖率门槛 70%
make test-domains                                   # 按 domain 独立进程顺序运行
make test-incremental GATE_BASE=upstream/dev        # PR 增量门禁
make lint                                           # 静态门禁集合
```

## 2. 规模与资源基线

| 指标 | 实测值 | 对 CI 的影响 |
|---|---|---|
| `tests/` Python 文件 | 2,956 个（其中 `test_*.py` 2,936 个） | 单进程全量运行耗时较长，需分域并行 |
| `src/` Python 文件 | 1,399 个（545,764 行） | 覆盖率采集有明显开销，宜按域分片 |
| 现有单 job 超时 | 20 分钟 | 全量 job 需单独放宽至 45–60 分钟 |
| 依赖安装 | `pip install -e ".[all,dev]"`（含 playwright 等） | 建议缓存 pip 与 3.12 虚拟环境，避免每 job 重复安装 |
| 覆盖率门槛 | `.coveragerc` `fail_under=70` | 分域运行时需合并 `.coverage` 后统一校验，不可逐域分别套用 70% |

## 3. 分阶段接入方案

### 阶段 1 · 文档对齐（本方案提交时完成）

- 更新 `CONTRIBUTING.zh.md` §7，如实列出 5 个工作流实际覆盖范围，并明确本地全量命令。
- 不改动任何现有 workflow，零 CI 风险。

### 阶段 2 · 观测型覆盖率报告（非阻断）

新增独立 workflow，仅在 PR 到 `dev` 时触发：

```bash
python -m pytest tests/ -q --cov --cov-report=xml --cov-report=term-missing
```

- `timeout-minutes: 60`，`continue-on-error: false`，但**不设置失败阈值**（不使用 `--cov-fail-under`），仅产出覆盖率报告供观测。
- 连续观测不少于 2 周，记录耗时、抖动与基线覆盖率分布。
- 若因超时或环境差异失败，先补齐缓存与分片，不直接放宽用例范围。

### 阶段 3 · 分域并行 + 覆盖率与构建门禁

按 `tests/README.md` 的 domain 划分（`arch contracts kernel insight api mgmt runtime`）拆分为并行 job，合并覆盖率后统一校验：

```bash
make test-domains
python -m pytest tests/ --cov --cov-fail-under=70
python -m build --no-isolation
```

- 合并 `.coverage` 数据后再执行 `fail_under=70`，避免单域分母过小导致误判。
- 构建校验产出 wheel 与 sdist，确认 `pyproject.toml` 打包配置不回归。
- 不稳定用例按既有 `configs/runtime_quarantine_baseline.json` 机制登记并设到期清理，**禁止**通过下调 `fail_under` 或扩大默认 `-m` 排除范围来「变绿」。

### 阶段 4 · 依赖漏洞与许可证合规扫描

- 先以报告模式接入 `pip-audit` / `osv-scanner` 与许可证清单检查，校验 `pyproject.toml` 与 `requirements.txt` 的依赖清单同源性。
- 稳定后升级为阻断门禁，高危漏洞须有修复或经维护者审批的豁免记录。

## 4. 失败处置策略

| 场景 | 处置 | 禁止事项 |
|---|---|---|
| 新增用例在 CI 失败、本地通过 | 先对齐 CI 与本地 Python 版本 / 环境变量 / 服务依赖，必要时补充 `GRAPE_TEST_MYSQL_DSN` 类隔离服务 | 直接给用例加 skip |
| 覆盖率低于 70% | 补齐新增/改动路径的有效测试，或经审查确认后调整分母口径 | 下调 `fail_under` 或排除整个 domain |
| 偶发抖动 | 进 quarantine 基线并关联 Issue、设到期日 | 提高 `--reruns` 掩盖根因 |
| CI 资源超时 | 按 domain 分片并行 + 依赖缓存 | 缩减 `testpaths` 范围 |

## 5. 国标映射

GB/T 42560-2023 · 产品研发能力域 / 支持和保障能力域 / 过程改进能力域：验证与质量门禁应可复算、可审计，组织级流程文档须与自动化执行保持一致，并以量化阈值驱动过程稳定性改进。
