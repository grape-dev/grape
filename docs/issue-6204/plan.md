# Issue #6204 — 实现方案与任务拆解

## 设计决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 兜底位置 | `build_devops_agent_prompt()` 入口一次性归一化 | 调用点分散（webhook / A2A / 订阅 / 队列补派）且事件源不可控，入口兜底覆盖面最大；每个调用点各写一遍必然漂移 |
| 缺 payload 的行为 | 空 payload 继续构建 + 显式标注 | prompt 主体来自 A2A 上下文与 skill 上下文，payload 缺失不构成致命；静默拒绝=任务丢失，显式报错=用户可见但需求不可推进，均劣于「可执行 + 显式标注」 |
| 非 dict payload | `isinstance(..., dict)` 归一为 `{}` | `evt.get("payload") or {}` 对 `"x"` / `["x"]` 仍会 `AttributeError`（truthy 非 dict），必须按类型判定 |
| `repository` / `source` 缺失 | `.get(...) or ""` | 同属 `KeyError` 风险；`repo_key` 拼接可容忍空串，下游段（附件注入、插件能力段）自身有 `not repo_key` 早退 |
| 日志形态 | 保留 `Pipeline enqueue: prompt build failed` 主键 + 结构化追加字段 | 告警规则/排障 grep 按主键匹配，改动主键会断既有检索；追加字段不改语义 |
| 定位字段出处 | 抽 `_prompt_build_failure_fields()` 纯函数 | 日志行可单测（字段完整性回归），避免只能靠 `inspect.getsource` 断言 |
| `KeyError` 缺失键名 | `e.args[0]` | `KeyError('payload')` 的 `str(e)` 带引号，排障侧常误读为带引号的字符串；单独字段消除歧义 |
| 失败原因文案 | 追加 `missing_key=<k>`，截断 130 字符 | 事件终态可见，值班级无需翻日志即知缺哪个键 |

## 关键实现点

1. **入口归一化**（`src/kernel/prompt_builder.py:1246` 起）：
   ```python
   _payload_raw = evt.get("payload")
   payload = _payload_raw if isinstance(_payload_raw, dict) else {}
   number = extract_event_number(payload)   # 对 {} 返回 None，不抛
   repo = evt.get("repository") or ""
   _source = evt.get("source") or ""
   _rk = evt.get("repo_key", "") or ""
   ```
   同函数 4 处 `evt['source']:evt['repository']` 拼接、1 处
   `evt.get("payload", {}).get("pr_number")` 全部改为复用归一值。
2. **同源 helper**（`_pr_number_from_event`）：payload 非 dict 时同样归一为 `{}`，
   否则 QA 锚点分支在 `payload` 为 `"x"` 时抛 `AttributeError`（该分支在
   `build_devops_agent_prompt` 内、无 try 包裹）。
3. **入队失败日志**（`event_pipeline.py::_enqueue_pipeline_task`）：
   ```python
   _fail_fields = _prompt_build_failure_fields(repo_key, seq, issue_id, agent_type, evt, e)
   log.warning("Pipeline enqueue: prompt build failed: repo_key=%s issue_id=%s seq=%s "
               "event_type=%s agent_type=%s error=%s missing_key=%s detail=%s", ...)
   ```
   同时 `_fail_event` 原因追加 `missing_key=<k>`——失败信息可进事件终态。
4. **回归测试**（`tests/kernel/test_issue_6204_prompt_payload_fallback.py`，13 用例）：
   builder 四态（缺 payload / 缺 repository+source / payload=None / payload 非 dict）不抛异常；
   显式标注存在；payload 存在时行为不变；`_pr_number_from_event` 容错；
   失败字段完整性（KeyError 与非 KeyError 两支）；日志语句源级守卫；
   `_enqueue_pipeline_task` 真实走失败分支的日志与 `_fail_event` 行为级断言。

## 任务拆解（全部完成）

| # | 任务 | 文件 |
|---|---|---|
| 1 | 入口归一化 + 裸读点改造 | `src/kernel/prompt_builder.py` |
| 2 | 入队失败定位字段 + 结构化日志 | `src/domains/runtime/pipeline/event_pipeline.py` |
| 3 | 回归测试（builder 容错 + 日志字段/行为） | `tests/kernel/test_issue_6204_prompt_payload_fallback.py` |
| 4 | 需求 / 方案文档 | `docs/issue-6204/{spec,plan}.md` |

## 验证与门禁

- `python3 -m pytest -q tests/kernel/test_issue_6204_prompt_payload_fallback.py` → 13 passed
- `python3 -m pytest -q tests/kernel/test_prompt_builder.py tests/kernel/test_issue_5321_prompt_gate_fallback.py
  tests/mgmt/test_issue4301_workflows_scope_precheck.py tests/mgmt/test_issue_1090_plugin_capability.py
  tests/runtime/test_issue_4842_pr_head_worktree.py tests/runtime/test_issue_3790_scene_missing_source.py` → 全绿
- `python3 -m pytest -q tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py
  tests/runtime/test_issue_2245_git_writable.py` → 70 passed（AGENTS.md §6 运行时域门禁）
- `make lint`、`python3 scripts/check-arch.py` → PASS

> 说明：`tests/mgmt/test_qa_skill.py` 在 worktree 内失败属环境事实——官方技能已迁出
> 主仓（commit `fab89013a1`，build 期由独立 skills 仓下发），`skills/qa/qa/SKILL.md`
> 在仓内不存在，与本次改动无关。