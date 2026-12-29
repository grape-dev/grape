# Comment Style

适用对象：`src/domains/runtime/` 的运行域 Python 代码（路径均相对仓库根目录）：
- 任务编排 7 个文件：`src/domains/runtime/engine/service.py`、`src/domains/runtime/pipeline/event_pipeline.py`、`src/domains/runtime/engine/repogit.py`、`src/domains/runtime/a2a_dispatch.py`、`src/domains/runtime/routes/webhook.py`、`src/domains/runtime/routes/events.py`、`src/domains/runtime/event_store.py`。
- 设备域：`src/domains/runtime/agents/**`、`src/domains/runtime/engine/**`（目录内全部 `.py` 文件）与 `src/domains/runtime/routes/runtime.py`。

以上两条路径规则去重后的受治理文件集合由 `scripts/check_comment_hygiene.py` 的 `governed_files()` 枚举，文件数量以脚本实跑输出为准（不硬编码计数，避免随设备域新增文件漂移；`engine/service.py` 与 `engine/repogit.py` 同时属于任务编排与设备域前缀）。

以下口径同时由 `scripts/check_comment_hygiene.py` 在 `make lint` 中做软门禁。

## 删除口径

- 行注释中的 Issue 引用（`Issue #123`、`PR #123`、`QA #123`、独立 `#123` 等）一律不保留；承载唯一不变量时压缩为不含 Issue 号的单行说明，或迁移到 `docs/`。
- 历史叙述、过程叙述（原实现、旧写法、复审记录、事故复盘、批次说明等）不写在行注释里；需要留档的内容写进 `docs/`。
- ≥10 行连续行注释块不保留：压缩到 ≤3 行，或迁移到 `docs/`。
- `<undecided>` 默认不在行注释中保留：统一登记到对应 `docs/issue-*/pending-values.md`。例外：若该行注释所在的源文件路径已在 `docs/issue-*/pending-values.md` 台账的待定数值表登记行中登记（表格行，位于标题含 `Pending`/`待决策`/`待定` 的章节且不位于 `Source-backed`/`已定案`/`非待决策` 等非待定章节，单元格中以反引号写出仓库相对路径），则该文件内仅 `# 来源=五源登记：<undecided: ...>` 形态的登记注释允许保留；未登记路径、已登记文件内的普通形态 `<undecided>`、以及非待定表行提到的路径均仍判违规（Issue 引用与 ≥10 行连续块不受此例外影响，照旧判违规）。
- 行尾说明性注释随所在代码一并清理，只保留功能性标记与上述最小说明。

## 白名单

- docstring（模块 / 类 / 函数字符串）不扫描、不强制清理。
- 功能性标记：shebang、编码声明、`# noqa`、`# type:`、`# pragma`、`# fmt:`、`# pylint:`、`# mypy:`、编辑器模式行。
- 锁契约 / 跨模块契约 / 唯一不变量的单行说明；须满足单行、≤140 字符、无 Issue 引用与过程叙述，并保留 `#:` 属性文档形态。

## 软门禁规则

1. 行注释中不得新增 Issue 引用。
2. 行注释中不得新增 `<undecided>`（已在 `docs/issue-*/pending-values.md` 待定表登记源文件路径的 `来源=五源登记` 形态登记注释除外，见“删除口径”）。
3. 不得新增 ≥10 行连续行注释块。

门禁只扫描 `tokenize.COMMENT`，不扫描 docstring。变更文件相对基线按文件棘轮比较（不得高于基线计数）；全量模式下上述 `governed_files()` 枚举的全部受治理文件基线均为 0。基线不可解析时退化为直接检查上述全部受治理文件为 0。
