# Plan — Issue #5409

## 1. 门禁判定单一入口
`src/kernel/review_gate.py`（kernel 层，不 import domains，check-arch R1 安全）：

- 常量：`RUN_CHECKS` / `MAKEFILE` / `CHECK_ALL` / `CHECK_ARCH` / `CHECK_FLYWAY`；来源 `scene_mapping|probe|degraded`。
- `PROBE_CANDIDATES`：生成侧预探测的候选资产（含 `scripts/check-flyway.sh`）。
- `probe_gate_plan(present_paths)`：集合入参，按回退链返回 `{source, commands, not_observed}`。
  - 命中 `scripts/run-checks.sh` → `["bash scripts/run-checks.sh"]`；
  - 否则 `Makefile` → `["make lint", "make test"]`；
  - 否则 `scripts/check-all.sh` / `scripts/check-arch.py` → 逐个执行；
  - 否则 `scripts/check-flyway.sh` → `bash scripts/check-flyway.sh`；
  - 均无 → `degraded` + `STANDARD_NOT_OBSERVED`。
- `normalize_mapping_commands(raw)`：兼容 str / list / `{commands:[]}` / `{review_gate_commands:[]}`，去重去空。
- `mapped_gate_plan(raw)`：非空映射即 `scene_mapping`，否则 `None` 交探测。
- `load_repo_gate_mapping(repo_key, path=CONFIG_DIR/review-gate-mapping.json)`：仓库键精确 → `default`；缺文件/坏 JSON 返回 `[]`。
- `render_gate_section(plan=None)`：映射/探测/降级三态分别列出具体命令、探测命令或未观察项；`None`（探测不可用）输出通用五步探测链与统一记录格式。

## 2. Prompt 接线
`src/kernel/prompt_builder.py`
- 顶部 `from src.kernel import review_gate as _review_gate`。
- `_scene_advanced_options(repo_key, issue_id)`：公共 helper，统一 `resolve_scene_id` + `get_scene_advanced_options`（去重原两处解析）。
- `_review_gate_commands_from_opts(opts)`：读场景 `custom_fields` 中 `REVIEW_GATE_COMMANDS`（写入口只接受大写自定义字段），兼容顶层 `review_gate_commands`。
- `_probe_repo_gate_assets(repo_key)`：经 pipeline 端口调用 `repogit.probe_repo_gate_assets`，VCS contents 预探测候选资产（5 分钟缓存；探测失败返回 `None` 走通用指引）。
- `_resolve_review_gate_plan`：映射优先，否则探测；QA head 锚点段注入 `render_gate_section(plan)`，仅 `agent_type == "qa"` 且存在被审 PR 时输出。
- `src/domains/runtime/engine/repogit.py` 新增 `probe_repo_gate_assets`（VCS contents 读路径，全部候选失败返回 `None`）。

## 3. 配置
`configs/review-gate-mapping.example.json`：仓库键 → 命令数组 + `default` 兜底样例（复制为 `review-gate-mapping.json` 生效）。

## 4. 测试（先红后绿）
`tests/kernel/test_issue_5409_review_gate_probe.py`
- 探测分支：run-checks / Makefile / check-all+check-arch / check-flyway / 均无降级。
- 映射优先级与归一化、仓库键 vs default、缺文件降级。
- 渲染：旧硬编码措辞消失、统一记录格式在场、映射命令列出。
- Prompt 集成：QA 无映射且探测不可用时注入通用探测链；探测命中时列出该仓具体命令；场景 custom_fields / 映射文件端到端可读；有映射时优先列出且跳过探测；非 QA（sre）不注入。

## 5. 门禁
`python3 -m pytest tests/kernel/test_issue_5409_review_gate_probe.py tests/runtime/test_issue_4842_pr_head_worktree.py -q`；`make lint`；`python3 scripts/check-arch.py`。