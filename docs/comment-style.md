# Comment Style

适用对象：`src/domains/runtime/` 的运行域 Python 代码：
- 任务编排：`engine/service.py`、`pipeline/event_pipeline.py`、`engine/repogit.py`、`a2a_dispatch.py`、`routes/webhook.py`、`routes/events.py`、`event_store.py`。
- 设备域：`src/domains/runtime/agents/**`、`src/domains/runtime/engine/**`、`src/domains/runtime/routes/runtime.py`。

以下口径同时由 `scripts/check_comment_hygiene.py` 在 `make lint` 中做软门禁。

## 删除口径

- 行注释中的 Issue 引用（`Issue #123`、`PR #123`、`QA #123`、独立 `#123` 等）一律不保留；承载唯一不变量时压缩为不含 Issue 号的单行说明，或迁移到 `docs/`。
- 历史叙述、过程叙述（原实现、旧写法、复审记录、事故复盘、批次说明等）不写在行注释里；需要留档的内容写进 `docs/`。
- ≥10 行连续行注释块不保留：压缩到 ≤3 行，或迁移到 `docs/`。
- `<undecided>` 不在行注释中保留：统一登记到对应 `docs/issue-*/pending-values.md`。
- 行尾说明性注释随所在代码一并清理，只保留功能性标记与上述最小说明。

## 白名单

- docstring（模块 / 类 / 函数字符串）不扫描、不强制清理。
- 功能性标记：shebang、编码声明、`# noqa`、`# type:`、`# pragma`、`# fmt:`、`# pylint:`、`# mypy:`、编辑器模式行。
- 锁契约 / 跨模块契约 / 唯一不变量的单行说明；须满足单行、≤140 字符、无 Issue 引用与过程叙述，并保留 `#:` 属性文档形态。

## 软门禁规则

1. 行注释中不得新增 Issue 引用。
2. 行注释中不得新增 `<undecided>`。
3. 不得新增 ≥10 行连续行注释块。

门禁只扫描 `tokenize.COMMENT`，不扫描 docstring。变更文件相对基线按文件棘轮比较（不得高于基线计数）；任务编排 7 个文件与设备域受治理文件（`agents/**`、`engine/**`、`routes/runtime.py`）基线均为 0。基线不可解析时退化为直接检查上述全部受治理文件为 0。
