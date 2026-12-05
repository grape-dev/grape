# 方案设计：Issue #6082

## 方案概述

在 `src/domains/runtime/engine/` 新增唯一共享实现 `run_input_artifact.py`，把
「登记 / 取回 / 核验」三处收敛为一处口径，由 vod 运行时在 run 落盘与 artifact 接口中复用。
不新增公开路由（数据源在 vod 侧，本仓路由无 `runs/<id>` 目录），理由与 #5217 / #5928 一致。

## 交付物

| 文件 | 说明 |
|------|------|
| `src/domains/runtime/engine/run_input_artifact.py` | 唯一实现：清单登记、meta 回填、stage+path 取回、sha256 核验、收据、路径安全、原子写 |
| `docs/issue-6082/artifact.schema.json` | `artifacts.json` 记录 + 收据项载荷契约 |
| `docs/issue-6082/integration.md` | vod 侧接入契约（落盘 / 取回 / 读 meta）+ 消费方改动 + AC 映射 |
| `tests/runtime/test_issue_6082_run_input_artifact.py` | 26 条 run 级用例 |

## 落盘结构（run 目录约定）

```
runs/<id>/
├── input.json          # 引擎已落盘的原始输入（本单不改其写入）
├── meta.json           # 新增/回填 input_hash / input_stage / input_path / input_source
│                       #   / input_size / input_registered_at / updated_at（保留旧字段）
└── artifacts.json      # 新增：run artifact 清单 [{stage,path,source,sha256,size,...}]
```

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 登记方式 | 仅写 hash / 仅登记 artifact | **双做** | 单一任一项即可核验，双做互为备份，满足验收 |
| hash 算法 | 自定义 / sha256 | **sha256** | 标准可独立重算，跨语言/跨进程稳定 |
| 清单落点 | 塞进 meta / 独立 `artifacts.json` | **独立清单** | artifact 接口按 (stage,path) 检索，独立清单不与 meta 状态机耦合 |
| 不可验语义 | 当通过 / 显式不可验 | **显式不可验 + 告警** | 缺锚点不能静默判通过（Spec 风险项） |
| 路径校验 | 信任运行时 / 显式校验 | **显式校验** | `..`、绝对路径、符号链接逃逸一律拒 |
| 并发写 | 无锁 / 进程内 + flock | **双层锁 + 原子替换** | 并发 run 不写坏 meta/清单，读侧不见中间态 |

## 处理流程

1. 引擎 run 落盘：调用 `register_input_artifact(run_dir)` → 读 `input.json`、算 sha256、
   写 meta 与 artifacts.json；
2. artifact 接口：`resolve_artifact(run_dir, stage, path)` → 未登记 404，已登记返回记录，
   `read_artifact` 返回内容与现场 hash；
3. 收据校验：`build_input_integrity_receipt(run_dir)` → `verifiable` / `match` /
   `expected` / `actual` / `code` / `warning`。

## 测试策略（TDD）

- RED：先建测试（模块不存在 → ImportError）。
- GREEN：实现模块，覆盖登记、取回、核验、篡改、不可验、路径安全、幂等、原子写。
- 回归：`python3 -m pytest tests/runtime/test_issue_6082_run_input_artifact.py -q`。