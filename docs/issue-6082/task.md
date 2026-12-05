# 任务拆解：Issue #6082

| # | 任务 | 状态 |
|---|------|------|
| 1 | 现状核对：`grep -rn "runs/<id>\|01_clean\|input.json" src/`；确认 run 落盘 / artifact 路由不在本仓（#5217 / #5928 同型接入边界） | ✅ |
| 2 | RED：`tests/runtime/test_issue_6082_run_input_artifact.py`（模块不存在 → ImportError 留证） | ✅ |
| 3 | GREEN：`engine/run_input_artifact.py` —— 登记（meta.input_hash + artifacts.json）、stage+path 取回、sha256 独立核验、收据、路径安全、双层锁 + 原子写 | ✅ |
| 4 | 契约文档：`docs/issue-6082/artifact.schema.json`（清单/取回/收据载荷）+ `integration.md`（vod 接入 / 消费方改动 / AC 映射 / 跨仓声明） | ✅ |
| 5 | 契约一致性用例：schema required 字段与实现返回集合双向校验 | ✅ |
| 6 | 回归：`pytest tests/runtime/test_issue_6082_run_input_artifact.py` → 33 passed；AGENTS §6 三件套；`make lint`；`scripts/check-arch.py` | ✅ |
| 7 | 建 PR（base=weekly-mys）+ Issue 评论 + A2A 交办 qa | ✅ |
| 8 | vod 侧接线（落盘登记 / artifact 路由 / 收据读 meta）与部署取证 | ⏳ 本仓范围外 |