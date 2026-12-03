# Spec — Issue #5409 任务模板/锚点 gate 段门禁探测式回退链

## 目标
PR 审查任务模板/任务锚点 gate 段不再硬编码 `scripts/run-checks.sh`：目标仓库存在该脚本则照旧复跑；不存在则按仓库实际门禁资产回退；均无则标准降级并按统一格式记录实际执行命令与未观察项。场景/模板层「仓库 → 门禁命令」映射优先于自动探测。

## 现状（缺陷）
- `src/kernel/prompt_builder.py` 的 QA「被审 PR head（一致性锚点）」段固定写「门禁 `scripts/run-checks.sh` 在该 head 上复跑」。
- 目标仓库普遍无该脚本：`VodTeam/VOD-Project` 仅 `scripts/check-flyway.sh`；本仓 `grape-dev/grape` 仅有 `Makefile`、`scripts/check-all.sh`、`scripts/check-arch.py`。
- 后果：每轮 PR 审查门禁整体降级，QA 自行组合命令、逐项标注「未观察」，口径不可比。

## 改动范围
1. 新增 `src/kernel/review_gate.py`：门禁判定单一入口
   - `probe_gate_plan(present_paths)` 探测回退链：`scripts/run-checks.sh` → `Makefile`（`make lint`/`make test`）→ `scripts/check-all.sh` + `scripts/check-arch.py` → `scripts/check-flyway.sh` → 标准降级。
   - `mapped_gate_plan` / `normalize_mapping_commands`：场景/模板映射归一，映射非空优先。
   - `load_repo_gate_mapping`：模板层 `configs/review-gate-mapping.json`（仓库键精确 → `default` 兜底）。
   - `render_gate_section`：输出探测链 + 统一记录格式（`gate_source` / `executed` / `not_observed`）。
2. `src/kernel/prompt_builder.py`：移除 gate 段固定脚本措辞，注入探测式门禁段；生成时经 VCS contents 预探测仓库门禁候选资产（含 `scripts/check-flyway.sh`），并优先读取场景 `custom_fields.REVIEW_GATE_COMMANDS`（优先）> 模板映射文件。
3. 新增 `configs/review-gate-mapping.example.json` 作为映射配置样例（可选启用）。

## 验收标准
- [x] 无 `scripts/run-checks.sh` 仓库的 QA prompt 不再出现「固定复跑该脚本」的不可执行要求，生成时预探测存在资产并给出该仓可执行命令（Makefile / check-all / check-arch / check-flyway，如 VOD-Project 的 `bash scripts/check-flyway.sh`）。
- [x] 有 `scripts/run-checks.sh` 时仍优先只跑该脚本并记录 rc（行为不变）。
- [x] 均无统一门禁时走标准降级：命令置空、显式列出未观察项，统一记录格式。
- [x] 场景 `custom_fields.REVIEW_GATE_COMMANDS`（可写路径）/模板映射存在时优先于自动探测。
- [x] 新增探测分支 + 映射 + 场景/文件端到端回归用例；现有测试与 `make lint` 通过。

## 不做（Out of Scope）
- 各目标仓库补齐 `scripts/run-checks.sh`（仓库侧约定）。
- 技能包内容改造（已核查无 `run-checks` 来源）。
- 门禁执行引擎 / worker 侧变更。