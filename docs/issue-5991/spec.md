# Spec: Issue #5991 — 写入正文的普通代码文本不得被误判为命令/长驻进程

> 目标合入分支：`weekly-mys` | 来源：Issue #5991（user feedback 24169）
> 上游 Spec：Issue #5991 comment 206951552（不改写需求，仅落仓实施说明）

## Objective

- 区分「写入文件内容」与「执行命令」：bash 写文件时，正文中的普通代码文本
  （`start(...)`、`pytest`、`build` 等）是数据，不得参与命令目标路径/长驻进程
  关键字解析。
- 写文件型调用只保留命令主体、目标路径与重定向；被写入正文不进入解析。
- 真实长驻进程（`pytest`、`npm install`、`python3 -m http.server`）识别能力
  不回退；`extract_write_targets` 既有语义不变。

## Scope

### In Scope
- `src/domains/runtime/agents/command_paths.py`：新增写文件型调用识别
  （`is_file_write_command`）与进程扫描文本构造（`command_for_process_scan`），
  剥离闭合/未闭合 heredoc 正文及 echo/printf/cat/tee/sed 数据字面量。
- `src/domains/runtime/engine/stall_observe.py`：长驻进程关键字扫描改用上述
  语义；写文件型工具的 `content`/`new_string`/`diff` 等数据字段不再参与扫描。
- 回归测试：写正文含 `start(...)`/`pytest`/`build` 不误报；真实长驻命令仍识别。

### Out of Scope
- `DEVOPS_SKILLS_DIR` 技能包物化问题（由同批 24161/24166/24170/24175 跟踪）。
- 技能文档改写、命令白名单大幅调整、外部引擎二进制内部实现。

## Technical Approach

1. `is_file_write_command(command)`：
   - 显式重定向到真实文件（复用 `extract_write_targets`，fd 复制不算）→ 写文件；
   - 管道/串联段首命令命中 `tee/dd/cp/mv/install/...` → 写文件；
   - `cat/tee/dd` + heredoc 且无重定向 → 正文仍是待写入数据。
2. `command_for_process_scan(command)`：
   - 非写文件型 → 原样返回（真实命令不降级）；
   - 写文件型 → `mask_heredoc_bodies` + 未闭合 heredoc 尾部置空 +
     echo/printf/cat/tee/sed 引号数据置空；保留命令主体与重定向目标。
3. `stall_observe._tool_use_scan_blob(tool, input_json)`：
   - 写文件工具只扫 `path`，跳过正文内容；
   - bash 工具先解析 `command` 再过 `command_for_process_scan`；
   - 无法解析入参时沿用旧整段扫描（保守）。

## Acceptance Criteria

- [x] bash 写入正文含 `start(...)` / `pytest` / `build` 时，`long_running_hint`
      不置位（不误判长驻进程）。
- [x] 真实长驻/长耗时命令（`pytest`、`npm install`）仍置位 `long_running_hint`。
- [x] `extract_write_targets` 对写正文含代码文本的命令仍只返回真实重定向目标。
- [x] 现有 `command_paths` / `command_audit` / `stall_observe` 测试全绿。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 过度剥离导致真实命令未被识别 | Med | 仅对写文件型调用剥离；解释器内联脚本（`bash -c`/`python -c`）不剥离 |
| 未闭合 heredoc 误删目标 | Low | `extract_write_targets` 语义不变；仅在进程扫描文本中置空正文尾部 |
| 入参非标准 JSON | Low | 解析失败回退旧整段扫描，保持原行为 |