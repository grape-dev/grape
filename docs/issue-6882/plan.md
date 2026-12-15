# Issue #6882 — 方案设计

## 模块

| 模块 | 角色 |
|------|------|
| `src/domains/runtime/engine/incremental_gate.py` | 纯逻辑层：路径→域/守卫映射、安全子集回落与未覆盖标注、命令组装、三类归因、结论渲染（评审侧可 import 复用） |
| `scripts/pr_incremental_gate.py` | 执行入口 CLI：取变更清单（git diff --name-only 或 --files-from）、分批执行（单域超时）、预算控制、JSON/摘要输出 |
| `Makefile` | 新目标 `test-incremental`（GATE_BASE/GATE_ARGS 可覆盖），内部复用 `make lint` 与逐域 pytest |
| `tests/scripts/test_pr_incremental_gate.py` | 映射表与回落标注的守卫用例 |

## 设计

### 映射（plan_gate）

- 始终必跑（不受域收敛影响）：pytest 目标
  `tests/arch tests/contracts tests/architecture tests/engine_contract tests/sandbox_contract
  tests/scripts tests/test_import_symbol_integrity.py tests/test_no_conflict_markers.py
  tests/test_issue_2085_contract_guard_alert.py` + `make lint`（原样调用，含 7 个守卫 pytest 与
  arch ratchet 基线）。
- 变更路径→业务域：src/kernel→kernel；src/domains/{mgmt,runtime,insight}→同名域；
  src/api→api；src/domains/contracts→contracts（守卫集已含）；tests/<domain>→同域；
  Makefile/scripts/pyproject.toml/pytest.ini→tests/scripts+lint（守卫集已含，不属未覆盖）；
  deploy/**→tests/deploy + tests/contracts/test_deploy_contract.py + deploy-preflight。
- test-js 触发：变更命中 `tests/js/**`、`tests/api/js/**`、`src/api/**` 静态资源（js/css/html）。
- 无映射（docs/**、configs/**、未匹配、跨域）→ 安全子集 = 始终必跑集；结论标注
  「未覆盖域，存在漏检可能」；`--full-business-fallback` 可选改为执行全部业务域。

### 执行与预算（scripts 侧）

- 逐批执行：`make lint` → 每个守卫/业务域一批 `pytest -q <targets>`（单域超时
  `--timeout-domain`，总预算 `--timeout-total`，均可用 env 覆盖），命中 test-js 则
  `make test-js`，命中 deploy 则 `make deploy-preflight`。
- 超时/kill 归为「资源不足」，该批输出已完成/未执行清单，不整体超时退出。

### 归因（classify）

- 失败用例 id 与 `--baseline-failures` JSON 比对：不在基线 = 新增失败；在基线 = 基线既有。
- 批级 rc==2（pytest 收集/内部错误）或被信号杀死（returncode<0，含 -9/-137 oom-kill）或
  超时 → 资源不足（独立结论类型，不计为测试失败）。
- 退出码：0=通过（允许带未覆盖标注）；1=新增失败；3=资源不足。三类结论 JSON 均输出
  （`--json-out`），摘要人读（stdout）。

### 评审侧衔接（src/domains/runtime）

`incremental_gate.render_conclusion()` 输出「约束集/覆盖映射/三类归因/未覆盖标注」，
`to_test_evidence()` 转成既有 `TestEvidenceRecord` 兼容 dict，走既有 PR 描述/QA 报告
渲染 seam（git_repo_api merge_report_section）写回评审材料。

## 测试 seam

公开接口 = `plan_gate` / `classify_exit` / `attribute` / `build_gate_commands` /
`render_conclusion`；测试位于 tests/scripts（pytest 直测纯函数，不跑真实门禁）。
