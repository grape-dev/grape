# Plan: Issue #5220

## 改动点

| 模块 | 改动 |
|------|------|
| `src/api/a2a_dispatch_guard.py` | 新增根因签名提取、同根因匹配、在途候选查询（open PR + 兄弟 Issue）、归并留痕与边界标注；配置读取支持 env 覆盖 |
| `src/api/a2a_dispatch.py` | `run_a2a_dispatch` 入口对 coding 派发执行在途复核：命中同根因返回 `skipped=duplicate_root_cause` 并把事件置 skipped；边界不明确时写入 `payload.potential_related_issues` |
| `tests/runtime/test_issue_5220_inflight_root_cause.py` | 覆盖命中归并（PR/兄弟 Issue）、边界标注、fail-open、非 coding 跳过、时间窗/阈值配置、run_a2a_dispatch 接入 |

## 判定规则

- 根因签名 = `skill`（反馈正文 `skill=`）+ `category`（`category=`）+ ASCII 代码实体/错误码关键词集合。
- `same`：技能相同 + 类别相同 + 关键词重合 ≥ 阈值 → 归并。
- `potential`：技能或类别相同且有关键词重合，或关键词强重合 → 仅标注。
- 候选查询异常 → `degraded`，放行。

## 入口与兼容

- 接入位置与 terminal / terminal-replay guard 同层，早于实际执行派发。
- `force=true` / 人工重派（reissue）保持越过语义。
- 候选查询带 60s 结果缓存（注入 reader 时不缓存），降低热路径重复 VCS 读。