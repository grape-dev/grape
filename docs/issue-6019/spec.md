# Spec: Issue #6019 — bash 命令解析器误拦截 JS 代码文本中的服务类命令字样

> 目标合入分支：`weekly-mys` | 来源：Issue #6019（user feedback 24454）

## Objective

区分「写入文件内容」与「执行命令」：bash / heredoc 写文件时，正文中的
`newGame()`、`re` 前缀方法调用等 JS 代码文本是数据，不得参与命令目标路径与
服务类命令/长驻进程判定。真实服务启动命令（`npm run dev`、`node server.js`、
`python3 -m http.server`）与长耗时命令（`pytest`、`npm install`）识别不回退。

## Scope

### In Scope
- `src/domains/runtime/agents/command_paths.py`：命令段/数据段精确切分，闭合/
  未闭合 heredoc（`<<EOF`、`<<'EOF'`、`<<-EOF`、多 heredoc）正文与
  `cat >/>>`、`tee`、`printf` 等写文件载荷做等长掩码；仅命令段参与路径/进程判定。
- `src/domains/runtime/engine/stall_observe.py`：长驻进程关键字扫描改用上述语义；
  写文件工具正文（`content`/`new_string`/`diff`）与 `path` 不参与扫描。
- 回归测试：写入含 `newGame()`/`re-` 前缀方法的代码不误拦；反馈提交引用同一段
  代码文本不误拦；真实启动命令拦截能力不减弱。

### Out of Scope
- 技能包物化降级（同批其它反馈跟踪）。
- 外部引擎二进制内部实现；安全白名单体系大幅调整。

## Technical Approach

1. `is_file_write_command(command)`：
   - 显式重定向到真实文件（复用 `extract_write_targets`，fd 复制不算）；
   - 管道/串联段首命令命中 `tee/dd/cp/mv/install`；
   - `cat/tee/dd` + heredoc 且无重定向。
2. `command_for_process_scan(command)`：
   - 数据型 CLI 参数（`--json '...'` 等）的引号值始终掩码，不计入长驻扫描；
   - 非写文件型调用其余内容原样返回；
   - 写文件型调用仅剥离「作为写入数据」的闭合/未闭合 heredoc 正文与
     echo/printf/cat/tee/sed 引号数据，保留命令主体、目标路径与重定向；
   - heredoc 消费命令是解释器（`bash`/`sh`/`python`/`node` 等），或管道下游是
     解释器（`cat <<EOF | bash`）时，正文是被执行脚本，保留参与长驻扫描；
   - 多 heredoc（`cat <<A <<B`）正文按 opener 顺序依次消费，正文内与后续定界符
     同名的行不会导致提前收尾。
3. `stall_observe._tool_use_scan_blob`：写文件工具精确名匹配只保留工具名；bash
   工具命令过 `command_for_process_scan`；入参非 JSON 时保守沿用整段扫描。

## Acceptance Criteria
- [ ] heredoc（含多 heredoc、`<<-EOF`）正文含 `newGame()`、`re-` 前缀方法调用时，
      写文件命令目标路径解析成功，长驻扫描不置位。
- [ ] `cat >> file`、`tee`、`printf` 写文件载荷不被误拦。
- [ ] 反馈提交命令引用同一段代码文本不被误拦。
- [ ] `npm run dev`、`node server.js`、`pytest`、`npm install` 等真实命令识别不减弱。
- [ ] `bash/sh <<EOF`（含重定向、`| tee`）、`cat <<EOF | bash` 等解释器消费的
      heredoc 仍识别为长驻命令，不因掩码过度漏判。
- [ ] 既有 `command_paths` / `command_audit` / `stall_observe` 测试全绿。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|-----------|
| 掩码过度导致真实命令漏判 | High | 仅对写文件型调用剥离；真实启动/长耗时命令用例回归全绿 |
| 多 heredoc 边界解析错误 | Med | 顺序消费正文，正文内同名定界符行不提前收尾，补边界用例 |
| 未闭合 heredoc 误删后续命令 | Med | 未闭合尾部仅在原始文本上判定一次，之后再掩码闭合正文 |