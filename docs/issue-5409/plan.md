> 状态说明：本文为 #5409 实施阶段的存档；`src/kernel/review_gate.py` 与派发期门禁预探测已随 QA prompt 门禁段移除而退役（PR #3638）。

# Plan — Issue #5409

## 1. 门禁判定单一入口
`src/kernel/review_gate.py`（kernel 层，不 import domains，check-arch R1 安全）：

- 常量：`RUN_CHECKS` / `MAKEFILE` / `CHECK_ALL` / `CHECK_ARCH` / `CHECK_FLYWAY`；来源 `scene_mapping|probe|degraded`。
- **探测单一原语**：仓库资产探测统一复用基线 `repogit.probe_gate_entry`（按被审 head ref 探测、校验 Makefile `lint`/`test` 目标、缺失则回退组成脚本），本模块不再自带默认分支资产探测。
- `plan_from_probe_entry(entry)`：把探测结果归一为 `{source: probe, commands, not_observed}`；未命中返回 `None`。
- `degraded_gate_plan(entry)`：标准降级 `{source: degraded, commands: [], not_observed: STANDARD_NOT_OBSERVED, detail, pr_commands}`。
- `normalize_mapping_commands(raw)`：兼容 str / list / `{commands:[]}` / `{review_gate_commands:[]}`，去重去空。
- `mapped_gate_plan(raw)`：非空映射即 `scene_mapping`，否则 `None` 交探测。
- `load_repo_gate_mapping(repo_key, path=CONFIG_DIR/review-gate-mapping.json)`：仓库键精确 → `default`；缺文件/坏 JSON 返回 `[]`。
- `render_gate_section(plan=None)`：映射/探测/降级三态分别列出具体命令、探测命令或未观察项；`None`（探测不可用）输出通用五步探测链与统一记录格式。一次 QA prompt 只输出该单一门禁段。

## 2. Prompt 接线
`src/kernel/prompt_builder.py`
- 顶部 `from src.kernel import review_gate as _review_gate`。
- `_scene_advanced_options(repo_key, issue_id)`：公共 helper，统一 `resolve_scene_id` + `get_scene_advanced_options`（去重原两处解析）。
- `_review_gate_commands_from_opts(opts)`：读场景 `custom_fields` 中 `REVIEW_GATE_COMMANDS`（写入口只接受大写自定义字段），兼容顶层 `review_gate_commands`。
- `_resolve_review_gate_plan(repo_key, pr_number, payload, issue_id)`：映射优先，否则 `_probe_review_gate`（经 pipeline 端口调用 `repogit.probe_gate_entry`，按被审 head ref）→ `plan_from_probe_entry`，未命中则 `degraded_gate_plan`。
- 删除 prompt 中重复的 #5321 静态段与旧 #5409 探测段，QA head 锚点仅注入一次 `render_gate_section(plan)`（仅 `agent_type == "qa"` 且存在被审 PR）。
- `src/domains/runtime/engine/repogit.py`：增强 `probe_gate_entry`——Makefile 目标校验后缺失继续回退 `check-all.sh`/`check-arch.py`/`check-flyway.sh`，返回 `commands` 列表；删除本 PR 新增的默认分支探测 `probe_repo_gate_assets`。

## 3. 配置
`configs/review-gate-mapping.example.json`：仓库键 → 命令数组 + `default` 兜底样例（复制为 `review-gate-mapping.json` 生效）。

## 4. 测试（先红后绿）
`tests/kernel/test_issue_5409_review_gate_probe.py`
- 探测结果归一：命中/未命中；降级 plan 保留 detail / PR 声明命令。
- 映射优先级与归一化、仓库键 vs default、缺文件降级。
- 渲染：旧硬编码措辞消失、统一记录格式在场、映射命令列出。
- Prompt 集成：grape 仓只出现一套门禁口径（`make test`，不再叠加静态 `make lint`/check-arch）；探测命中时列出该仓具体命令；场景 custom_fields / 映射文件端到端可读；有映射时优先列出且跳过探测；非 QA（sre）不注入。
`tests/runtime/test_issue_5409_gate_asset_probe.py`
- `probe_gate_entry` 校验 Makefile 目标；空 Makefile 目标 → 回退 check-arch / check-all / check-flyway，不下发 `make lint`/`make test`。
`tests/kernel/test_issue_5321_prompt_gate_fallback.py`
- 旧静态双分支清单已删除，锚点只剩统一探测段。

## 5. 门禁
`python3 -m pytest tests/kernel/test_issue_5409_review_gate_probe.py tests/runtime/test_issue_5409_gate_asset_probe.py tests/runtime/test_issue_5264_gate_probe_anchor.py tests/kernel/test_issue_5321_prompt_gate_fallback.py tests/runtime/test_issue_4842_pr_head_worktree.py -q`；`make lint`；`python3 scripts/check-arch.py`。