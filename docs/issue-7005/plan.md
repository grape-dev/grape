# 方案设计

## 改动点
1. `src/domains/runtime/agents/executor.py` `_apply_runtime_env_contract`：
   - `_agent_type` 解析前移（复用同一份，不重复实现）。
   - 双缺失支：置 `env["GRAPE_WORK_BRANCH_SOURCE"]="repo_default"`；agent_type ∈ {coding, qa} → WARNING（保留原签名语义并注明 repo_default 落点）；其余 Issue 域 → info。
   - 两支建立基线（补齐/覆盖）与非 Issue 域回退支：`pop("GRAPE_WORK_BRANCH_SOURCE")`，防止标记残留矛盾。
2. `src/domains/mgmt/pipeline_config.py` `create_custom_scene`：insert/update 后读该行 advanced_options，无 work_branch 且节点 tag 含 coding/qa → WARNING（容忍列缺失/解析失败，零阻断）。

## 测试 seam
- 运行时：`ex._apply_runtime_env_contract(env, ...)` + mock `_read_scene_work_branch`（同 #6419 测试口径）。
- 注册期：内存 sqlite + monkeypatch `_db`（同 tests/api/test_issue3914_scene_skill_id.py 口径）。

## 兼容性
- 不新增失败路径、不置 awaiting_input（Issue 验收「二者有其一」：选结构化留痕方案，零行为破坏平滑过渡）。
